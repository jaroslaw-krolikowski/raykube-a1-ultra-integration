"""The first connect in async_setup_entry is bounded and retried by HA.

Based on the fix by Hezi Israeli (@Heziis). The setup tests are skipped when
homeassistant is not installed; the BLE-layer test runs without it.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "tuya_local_ble"))

from tuya_ble import TuyaBLEDevice  # noqa: E402

LOCK_MAC = "DC:23:51:00:00:01"


def test_cancelled_connect_is_not_swallowed():
    """A cancelled setup (timeout, reload, stop) must end the connect loop.

    The handshake used bare ``except:``, which caught CancelledError and
    retried, so ``asyncio.wait_for`` could not stop it.
    """
    device = TuyaBLEDevice(None, SimpleNamespace(address=LOCK_MAC, name="lock"))
    client = MagicMock(is_connected=True)
    client.start_notify = AsyncMock(side_effect=asyncio.CancelledError)
    connects = AsyncMock(return_value=client)

    async def scenario():
        with patch("tuya_ble.tuya_ble.establish_connection", connects), patch.object(
            device, "_select_characteristics"
        ):
            with pytest.raises(asyncio.CancelledError):
                await device._ensure_connected()

    asyncio.run(scenario())
    assert connects.await_count == 1


def test_stop_ends_queued_connect_loops_promptly():
    """stop() must not wait for reconnects queued on the connect lock.

    A failed handshake write queues _reconnect() tasks on _connect_lock. Each
    used to run a fresh 100-attempt loop before stop() got the lock, so a
    failed setup could hang in cleanup after the startup bound.
    """
    from bleak.exc import BleakError

    device = TuyaBLEDevice(None, SimpleNamespace(address=LOCK_MAC, name="lock"))
    attempts = 0

    async def failing_connect(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.01)
        raise BleakError("no answer")

    async def scenario():
        with patch("tuya_ble.tuya_ble.establish_connection", failing_connect):
            loops = [asyncio.create_task(device._ensure_connected()) for _ in range(3)]
            await asyncio.sleep(0.05)
            await asyncio.wait_for(device.stop(), 1)
            await asyncio.wait_for(asyncio.gather(*loops), 1)

    asyncio.run(scenario())
    assert attempts < 20  # 3 full loops would be 300
    assert device.connection.state == "disconnected"


def test_connect_overtaken_by_stop_is_closed():
    """A handshake that finishes after stop() was requested must not leave a link."""
    device = TuyaBLEDevice(None, SimpleNamespace(address=LOCK_MAC, name="lock"))
    client = MagicMock(is_connected=True)
    client.start_notify = AsyncMock()
    client.disconnect = AsyncMock()

    async def handshake_step(*args, **kwargs):
        device._expected_disconnect = True  # stop() requested meanwhile
        return True

    async def scenario():
        with patch(
            "tuya_ble.tuya_ble.establish_connection", AsyncMock(return_value=client)
        ), patch.object(device, "_select_characteristics"), patch.object(
            device, "_send_packet_while_connected", handshake_step
        ):
            await asyncio.wait_for(device._ensure_connected(), 1)

    asyncio.run(scenario())
    client.disconnect.assert_awaited_once()
    assert device._client is None
    assert device.connection.state == "disconnected"


def test_stop_disconnects_even_if_stop_notify_fails():
    device = TuyaBLEDevice(None, SimpleNamespace(address=LOCK_MAC, name="lock"))
    client = MagicMock(is_connected=True)
    client.stop_notify = AsyncMock(side_effect=RuntimeError("No notify session"))
    client.disconnect = AsyncMock()
    device._client = client

    asyncio.run(device.stop())
    client.disconnect.assert_awaited_once()


class FakeDevice:
    """TuyaBLEDevice stand-in whose first status read we control."""

    def __init__(self, update):
        self.update = update
        self.stop = AsyncMock()
        self.initialize = AsyncMock()
        self.product_id = "hc7n0urm"


async def _setup(device: FakeDevice) -> None:
    import custom_components.tuya_local_ble as integration

    entry = SimpleNamespace(data={"address": LOCK_MAC}, options={})
    with patch.object(integration, "STARTUP_TIMEOUT", 0.05), patch.object(
        integration.bluetooth, "async_ble_device_from_address", return_value=object()
    ), patch.object(integration, "HASSTuyaBLEDeviceManager"), patch.object(
        integration, "TuyaBLEDevice", return_value=device
    ), patch.object(integration, "get_device_product_info"), patch.object(
        integration, "TuyaBLECoordinator"
    ):
        await integration.async_setup_entry(MagicMock(), entry)


def test_silent_lock_makes_the_entry_not_ready_and_disconnects():
    pytest.importorskip("homeassistant")
    from homeassistant.exceptions import ConfigEntryNotReady

    async def never_answers():
        await asyncio.sleep(3600)

    device = FakeDevice(never_answers)

    async def scenario():
        with pytest.raises(ConfigEntryNotReady):
            await _setup(device)

    asyncio.run(scenario())
    device.stop.assert_awaited_once()


def test_failed_connect_makes_the_entry_not_ready():
    """All connect attempts failing used to be an unhandled setup error."""
    pytest.importorskip("homeassistant")
    from bleak_retry_connector import BleakNotFoundError
    from homeassistant.exceptions import ConfigEntryNotReady

    device = FakeDevice(AsyncMock(side_effect=BleakNotFoundError()))
    device.stop.side_effect = RuntimeError("adapter gone")  # cleanup must not mask it

    async def scenario():
        with pytest.raises(ConfigEntryNotReady):
            await _setup(device)

    asyncio.run(scenario())
    device.stop.assert_awaited_once()
