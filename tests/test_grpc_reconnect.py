"""Tests for gRPC auto-reconnect when the notify stream drops."""

from __future__ import annotations

import asyncio
import errno
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from pybravia_connect import AuthError
from pybravia_connect import ConnectionError as BraviaConnectionError

from custom_components.bravia_quad.bravia_connect_backend import BraviaConnectBackend
from custom_components.bravia_quad.bravia_grpc_client import BraviaGrpcClientAsync

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from custom_components.bravia_quad.notify_state import NotifyStateUpdate


@pytest.fixture(autouse=True)
def _mock_ensure_external_control() -> None:
    with patch(
        "custom_components.bravia_quad.bravia_grpc_client.async_ensure_external_control_enabled",
        new=AsyncMock(),
    ):
        yield


@pytest.fixture
def grpc_async() -> BraviaGrpcClientAsync:
    client = BraviaGrpcClientAsync(
        "192.168.1.50",
        device_id="dev",
        key_id="kid",
        session_key="s" * 64,
        hmac_key="h" * 64,
    )
    client._connected = True
    client._client._notify_state = {"main.power": True}
    return client


def _fake_start_notify_factory(
    *,
    lose_after: int = 1,
    stop_client: BraviaGrpcClientAsync | None = None,
) -> Any:
    """Return a start_notify that signals connection_lost after *lose_after* starts."""
    calls = {"n": 0}

    def fake_start_notify(
        on_delta: Callable[[str, Any], None],
        on_connection_lost: Callable[[], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
    ) -> None:
        del on_delta, on_reconnect
        calls["n"] += 1
        if calls["n"] >= lose_after and on_connection_lost is not None:
            on_connection_lost()
            if stop_client is not None and calls["n"] >= 2:
                stop_client._notify_stop.set()
                stop_client._notify_restore_event.set()

    fake_start_notify.calls = calls  # type: ignore[attr-defined]
    return fake_start_notify


def _fake_connect(client: BraviaGrpcClientAsync) -> AsyncMock:
    """Return an async_connect that succeeds like the real one."""

    async def connect() -> bool:
        client._set_connected(connected=True)
        return True

    return AsyncMock(side_effect=connect)


async def test_reconnects_after_notify_stream_ends(
    grpc_async: BraviaGrpcClientAsync,
) -> None:
    """When notify connection_lost fires, the manager should restore the session."""
    fake_start = _fake_start_notify_factory(lose_after=1, stop_client=grpc_async)
    grpc_async._client.start_notify = fake_start  # type: ignore[method-assign]
    grpc_async._client.stop_notify = MagicMock()
    grpc_async._client.close = MagicMock()
    grpc_async.async_connect = _fake_connect(grpc_async)
    grpc_async.async_fetch_capabilities = AsyncMock(return_value=frozenset({"power"}))
    grpc_async.async_seed_notify_from_snapshot = AsyncMock(return_value=3)
    grpc_async.async_backfill_entity_paths = AsyncMock(return_value=(0, 0, 0))

    with patch.object(grpc_async, "_async_wait", new=AsyncMock()):
        await grpc_async.async_start_notify()
        await asyncio.wait_for(grpc_async._notify_task, timeout=2.0)

    grpc_async.async_connect.assert_awaited()
    grpc_async.async_seed_notify_from_snapshot.assert_awaited()
    assert fake_start.calls["n"] >= 2


async def test_reconnect_callback_and_snapshot_callbacks(
    grpc_async: BraviaGrpcClientAsync,
) -> None:
    """Successful reconnect should refresh HA callbacks from cached notify_state."""
    updates: list[NotifyStateUpdate] = []

    def capture(update: NotifyStateUpdate) -> None:
        updates.append(update)

    grpc_async.add_state_callback(capture)
    reconnect_cb = AsyncMock()
    grpc_async.set_reconnect_callback(reconnect_cb)

    fake_start = _fake_start_notify_factory(lose_after=1, stop_client=grpc_async)
    grpc_async._client.start_notify = fake_start  # type: ignore[method-assign]
    grpc_async._client.stop_notify = MagicMock()
    grpc_async._client.close = MagicMock()
    grpc_async.async_connect = _fake_connect(grpc_async)
    grpc_async.async_fetch_capabilities = AsyncMock(return_value=frozenset({"power"}))
    grpc_async.async_seed_notify_from_snapshot = AsyncMock(return_value=1)
    grpc_async.async_backfill_entity_paths = AsyncMock(return_value=(0, 0, 0))

    with patch.object(grpc_async, "_async_wait", new=AsyncMock()):
        await grpc_async.async_start_notify()
        await asyncio.wait_for(grpc_async._notify_task, timeout=2.0)

    reconnect_cb.assert_awaited_once()
    assert any(u.path == "main.power" for u in updates)


async def test_disconnect_stops_connection_manager(
    grpc_async: BraviaGrpcClientAsync,
) -> None:
    """Intentional shutdown should not keep retrying reconnect."""

    def fake_start_notify(
        on_delta: Callable[[str, Any], None],
        on_connection_lost: Callable[[], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
    ) -> None:
        del on_delta, on_connection_lost, on_reconnect

    grpc_async._client.start_notify = fake_start_notify  # type: ignore[method-assign]
    grpc_async._client.stop_notify = MagicMock()
    grpc_async._client.close = MagicMock()

    with patch.object(grpc_async, "_async_wait", new=AsyncMock()):
        await grpc_async.async_start_notify()
        await grpc_async.async_disconnect()

    assert grpc_async._notify_task is None
    assert not grpc_async.is_connected


class FakeDevice:
    """Backend stand-in: counts sessions and behaves like the library worker."""

    def __init__(self, client: BraviaGrpcClientAsync) -> None:
        """Attach to *client* and start with one open session."""
        self.sessions = 1
        self.open = True
        self.streams: list[Callable[[str, Any], None]] = []
        self.exec_results: list[bool] = []
        self.stale = False
        backend = client._client
        backend.connect = self._connect  # type: ignore[method-assign]
        backend.close = self._close  # type: ignore[method-assign]
        backend.stop_notify = MagicMock()  # type: ignore[method-assign]
        backend.start_notify = self._start_notify  # type: ignore[method-assign]
        backend.fetch_capabilities = MagicMock(return_value=frozenset())  # type: ignore[method-assign]
        backend.get_states = MagicMock(return_value={"power": True})  # type: ignore[method-assign]
        backend.exec_command = self._exec  # type: ignore[method-assign]

    def _connect(self, *_args: Any, **_kwargs: Any) -> None:
        time.sleep(0.02)  # give concurrent callers a chance to overlap
        self.sessions += 1
        self.open = True
        self.stale = False

    def _close(self) -> None:
        # Like the library: the notify thread ends without on_connection_lost.
        self.open = False

    def _start_notify(self, on_delta: Any, *_callbacks: Any) -> None:
        if not self.open:
            msg = "not connected"
            raise BraviaConnectionError(msg)
        self.streams.append(on_delta)

    def _exec(self, *_args: Any, **_kwargs: Any) -> bool:
        if self.stale:
            return False
        return self.exec_results.pop(0) if self.exec_results else True


@pytest.fixture
async def device(
    grpc_async: BraviaGrpcClientAsync,
) -> AsyncGenerator[FakeDevice]:
    """Run the connection manager against a fake device."""
    device = FakeDevice(grpc_async)
    with (
        patch.object(grpc_async, "_grpc_port_connect_ex", return_value=0),
        patch.object(
            grpc_async, "async_backfill_entity_paths", AsyncMock(return_value=(0, 0, 0))
        ),
    ):
        await grpc_async.async_start_notify()
        await _until(lambda: len(device.streams) == 1)
        yield device
        await grpc_async.async_disconnect()


async def _until(condition: Callable[[], bool]) -> None:
    """Wait for *condition* or fail the test."""
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    pytest.fail("condition not met in time")


async def test_push_updates_continue_after_failed_command(
    grpc_async: BraviaGrpcClientAsync, device: FakeDevice
) -> None:
    """The rebuilt session gets its own notify stream."""
    updates: list[NotifyStateUpdate] = []
    grpc_async.add_state_callback(updates.append)
    device.exec_results = [False, True]

    assert await grpc_async.async_exec_command("mute", bool_value=True)

    await _until(lambda: len(device.streams) == 2)
    updates.clear()
    device.streams[-1]("mute", True)
    await _until(lambda: bool(updates))
    assert updates[-1].path == "mute"
    assert grpc_async.is_connected


async def test_concurrent_failures_share_one_restore(
    grpc_async: BraviaGrpcClientAsync, device: FakeDevice
) -> None:
    """A scene hitting a stale session rebuilds it once, not once per command."""
    device.stale = True

    results = await asyncio.gather(
        *(
            grpc_async.async_exec_command(path, bool_value=True)
            for path in ("mute", "power", "sound_setting.night_mode", "volume")
        )
    )

    assert results == [True] * 4
    assert device.sessions == 2


async def test_command_during_restore_uses_the_new_session(
    grpc_async: BraviaGrpcClientAsync, device: FakeDevice
) -> None:
    """A command sent while the session is being rebuilt waits for it."""
    device.exec_results = [False]
    first = asyncio.create_task(grpc_async.async_exec_command("mute", bool_value=True))
    await _until(lambda: not grpc_async.is_connected)

    assert await grpc_async.async_exec_command("power", bool_value=True)
    assert await first
    assert device.sessions == 2


async def test_restore_does_not_recurse_through_external_control(
    grpc_async: BraviaGrpcClientAsync, device: FakeDevice
) -> None:
    """gRPC-only models: a rejected external control write ends the attempt."""

    async def ensure(_host: str, *, grpc_client: BraviaGrpcClientAsync) -> MagicMock:
        await grpc_client.async_exec_command(
            "system_setting.external_control",
            bool_value=True,
            restore_on_failure=False,
        )
        return MagicMock(tcp_reachable=False)

    device.exec_results = [False] * 50
    with patch(
        "custom_components.bravia_quad.bravia_grpc_client.async_ensure_external_control_enabled",
        new=ensure,
    ):
        assert not await grpc_async.async_exec_command("mute", bool_value=True)

    assert device.sessions == 2


async def test_connection_manager_survives_unexpected_errors(
    grpc_async: BraviaGrpcClientAsync,
) -> None:
    """An error while restoring must not leave the entities unavailable for good."""
    device = FakeDevice(grpc_async)
    grpc_async._connected = False
    attempts = AsyncMock(side_effect=[RuntimeError("boom"), None])

    async def connect() -> bool:
        await attempts()
        device._connect()
        grpc_async._set_connected(connected=True)
        return True

    with (
        patch.object(grpc_async, "async_connect", connect),
        patch.object(grpc_async, "_async_wait", AsyncMock()),
        patch.object(
            grpc_async, "async_backfill_entity_paths", AsyncMock(return_value=(0, 0, 0))
        ),
    ):
        await grpc_async.async_start_notify()
        await _until(lambda: len(device.streams) == 1)
        assert grpc_async.is_connected
        await grpc_async.async_disconnect()


async def test_offline_device_is_reported_once(
    grpc_async: BraviaGrpcClientAsync, caplog: pytest.LogCaptureFixture
) -> None:
    """A bar that stays off must not fill the log on every retry."""
    with patch.object(
        grpc_async, "_grpc_port_connect_ex", return_value=errno.ECONNREFUSED
    ):
        for _ in range(3):
            assert not await grpc_async.async_connect()

    reported = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(reported) == 1
    assert reported[0].exc_info is None


@pytest.mark.parametrize("call", ["fetch_capabilities", "get_states", "exec_command"])
def test_backend_reports_raw_rpc_errors(call: str) -> None:
    """The library lets some gRPC errors through; the caller expects a failure."""
    backend = BraviaConnectBackend()
    lib = MagicMock()
    lib.get_capabilities.side_effect = grpc.RpcError("unavailable")
    lib.get_states.side_effect = grpc.RpcError("unavailable")
    lib.exec_command.side_effect = grpc.RpcError("unavailable")
    backend._lib = lib

    args = ("power", True) if call == "exec_command" else ()
    assert not getattr(backend, call)(*args)
    assert backend.last_rpc_error == "unavailable"


@pytest.mark.parametrize(
    "error", [BraviaConnectionError("not ready"), AuthError("rejected")]
)
def test_backend_closes_channel_after_failed_connect(error: Exception) -> None:
    """Every failed attempt would otherwise leave a gRPC channel open."""
    backend = BraviaConnectBackend()
    with patch(
        "custom_components.bravia_quad.bravia_connect_backend.BraviaConnectClient"
    ) as lib:
        lib.return_value.connect.side_effect = error
        with pytest.raises(type(error)):
            backend.connect("host", 1, keys={"device_id": "d", "hmac_key": "h"})

    lib.return_value.close.assert_called_once()
