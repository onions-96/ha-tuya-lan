"""Keeps one device connected and tracks its data points."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONFIRM_TIMEOUT,
    FULL_POLL_INTERVAL,
    HEARTBEAT_INTERVAL,
    READ_TIMEOUT,
    RECONNECT_BACKOFF,
    UNAVAILABLE_GRACE,
)
from .protocol import TuyaClient, TuyaProtocolError

_LOGGER = logging.getLogger(__name__)

DpValue = bool | int | str


class TuyaLanDevice:
    """Owns the connection to one device and the latest known data points."""

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        host: str,
        device_id: str,
        local_key: str,
        version: str,
        known_dps: frozenset[str],
    ) -> None:
        self.hass = hass
        self.name = name
        self.device_id = device_id
        self.dps: dict[str, DpValue] = {}
        self._known_dps = known_dps
        # Data points we've sent but the device hasn't reported back yet.
        self._unconfirmed: set[str] = set()
        self._confirm_timer: asyncio.TimerHandle | None = None
        self.available = False
        self._client = TuyaClient(host, device_id, local_key, version)
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None
        self._unavailable_timer: asyncio.TimerHandle | None = None

    # -- listeners ------------------------------------------------------------ #

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(update)

        @callback
        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # -- lifecycle -------------------------------------------------------------- #

    @callback
    def async_start(self) -> None:
        self._task = self.hass.async_create_background_task(
            self._run(), f"tuya_lan {self.name}"
        )

    async def async_stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._client.close()
        # After the task has stopped, so its cleanup can't schedule new ones.
        self._cancel_confirm()
        if self._unavailable_timer:
            self._unavailable_timer.cancel()
            self._unavailable_timer = None

    async def _run(self) -> None:
        failures = 0
        while True:
            try:
                await self._client.connect()
                _LOGGER.debug("%s: connected", self.name)
                await self._client.send_query()
                failures = 0
                await self._read_loop()
            except asyncio.CancelledError:
                raise
            except (OSError, EOFError, TimeoutError, TuyaProtocolError) as err:
                # asyncio.IncompleteReadError is an EOFError subclass.
                if failures == 0:
                    _LOGGER.info("%s: connection lost: %s", self.name, err)
                else:
                    _LOGGER.debug("%s: connection failed: %s", self.name, err)
            except Exception:
                # A bug must never stop the device from reconnecting.
                _LOGGER.exception("%s: unexpected error, reconnecting", self.name)
            finally:
                await self._client.close()
                self._cancel_confirm()
                self._schedule_unavailable()
            delay = RECONNECT_BACKOFF[min(failures, len(RECONNECT_BACKOFF) - 1)]
            failures += 1
            await asyncio.sleep(delay)

    async def _read_loop(self) -> None:
        last_rx = last_tx = last_poll = time.monotonic()
        while True:
            now = time.monotonic()
            if now - last_tx >= HEARTBEAT_INTERVAL:
                if now - last_poll >= FULL_POLL_INTERVAL:
                    await self._client.send_query()
                    last_poll = now
                else:
                    await self._client.send_heartbeat()
                last_tx = now
            wait = max(0.1, HEARTBEAT_INTERVAL - (now - last_tx))
            frame = await self._client.read_frame(idle_timeout=wait)
            if frame is None:
                if time.monotonic() - last_rx > READ_TIMEOUT:
                    raise TimeoutError("device stopped responding")
                continue
            last_rx = time.monotonic()
            self._set_available()
            try:
                dps = self._client.decode(frame)
            except TuyaProtocolError as err:
                # The frame itself passed its integrity check; we just don't
                # understand its contents. Ignore it rather than reconnecting.
                _LOGGER.debug("%s: ignoring undecodable frame (cmd %s): %s", self.name, frame.cmd, err)
                continue
            if dps:
                # Keep only what this device type uses, so a buggy or hostile
                # device can't grow memory with endless new data points.
                dps = {k: v for k, v in dps.items() if k in self._known_dps}
            if dps:
                self._unconfirmed.difference_update(dps)
                self.dps.update(dps)
                self._notify()

    # -- availability ------------------------------------------------------------ #

    @callback
    def _set_available(self) -> None:
        if self._unavailable_timer:
            self._unavailable_timer.cancel()
            self._unavailable_timer = None
        if not self.available:
            self.available = True
            self._notify()

    @callback
    def _schedule_unavailable(self) -> None:
        # Brief reconnects are normal; only report unavailable if it lasts.
        if self.available and self._unavailable_timer is None:
            self._unavailable_timer = self.hass.loop.call_later(
                UNAVAILABLE_GRACE, self._mark_unavailable
            )

    @callback
    def _mark_unavailable(self) -> None:
        self._unavailable_timer = None
        if not self._client.connected and self.available:
            self.available = False
            self._notify()

    # -- control ----------------------------------------------------------------- #

    async def async_set_dps(self, dps: dict[str, DpValue]) -> None:
        """Send data points to the device and show them straight away."""
        if not self._client.connected:
            raise HomeAssistantError(f"{self.name} is not connected")
        # Marked before sending: the device's confirmation can arrive while
        # send_dps is still waiting for the write to finish.
        self._unconfirmed.update(dps)
        try:
            await self._client.send_dps(dps)
        except (OSError, ConnectionError) as err:
            self._unconfirmed.difference_update(dps)
            raise HomeAssistantError(f"Could not send to {self.name}: {err}") from err
        # Update optimistically so the UI doesn't flick back while the device
        # confirms. If it hasn't confirmed within CONFIRM_TIMEOUT, its real
        # state is read back (see _confirm_overdue).
        # Data points the device already reported back are left as it reported them.
        pending = {k: v for k, v in dps.items() if k in self._unconfirmed}
        if not pending:
            return
        if self._confirm_timer:
            self._confirm_timer.cancel()
        self._confirm_timer = self.hass.loop.call_later(CONFIRM_TIMEOUT, self._confirm_overdue)
        self.dps.update(pending)
        self._notify()

    @callback
    def _confirm_overdue(self) -> None:
        self._confirm_timer = None
        if self._unconfirmed and self._client.connected:
            # The device didn't report back what we sent, so the UI may be showing
            # a state it never reached. Ask for its real state; the read loop
            # applies the reply.
            _LOGGER.debug("%s: %s not confirmed, re-reading the device", self.name, sorted(self._unconfirmed))
            self._unconfirmed.clear()
            self.hass.async_create_background_task(self._requery(), f"tuya_lan {self.name} re-read")

    async def _requery(self) -> None:
        try:
            await self._client.send_query()
        except (OSError, ConnectionError):
            pass  # the read loop notices a dead connection and reconnects

    @callback
    def _cancel_confirm(self) -> None:
        self._unconfirmed.clear()
        if self._confirm_timer:
            self._confirm_timer.cancel()
            self._confirm_timer = None
