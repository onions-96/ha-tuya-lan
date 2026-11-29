"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/tuya_lan in every HA test."""
    yield


@pytest.fixture(autouse=True)
def allow_sockets(socket_enabled):
    """The fake devices listen on 127.0.0.1; the HA test toolkit blocks sockets by default."""
    yield
