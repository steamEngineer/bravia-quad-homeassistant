"""Tests for how a config entry is set up, reloaded, and unloaded."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_HOST, Platform
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bravia_quad import async_unload_entry
from custom_components.bravia_quad.const import (
    CONF_FEATURE_UNAVAILABLE_REASONS,
    CONF_GRPC_DEBUG,
    CONF_GRPC_SEEDS_POLL,
    CONF_HAS_SUBWOOFER,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_GRPC,
)

from .conftest import get_entity_id_by_unique_id_suffix

if TYPE_CHECKING:
    from collections.abc import Generator

    from homeassistant.core import HomeAssistant


@pytest.fixture
def grpc_config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry that uses the gRPC transport."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bravia Quad",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_TRANSPORT: TRANSPORT_GRPC,
            CONF_HAS_SUBWOOFER: False,
        },
        unique_id="8804927",
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def setup_grpc_client(
    grpc_client: MagicMock, mock_bravia_http_client: MagicMock
) -> Generator[AsyncMock]:
    """Return the function that opens the gRPC session, without platforms."""
    del mock_bravia_http_client
    grpc_client.async_disconnect = AsyncMock()
    with (
        patch("custom_components.bravia_quad.PLATFORMS", []),
        patch(
            "custom_components.bravia_quad.async_setup_grpc_client",
            AsyncMock(return_value=grpc_client),
        ) as setup,
    ):
        yield setup


async def test_changed_options_reload_the_entry_once(
    hass: HomeAssistant,
    grpc_config_entry: MockConfigEntry,
    setup_grpc_client: AsyncMock,
) -> None:
    """Options are read during setup."""
    await hass.config_entries.async_setup(grpc_config_entry.entry_id)
    flow = await hass.config_entries.options.async_init(grpc_config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={CONF_GRPC_DEBUG: True, CONF_GRPC_SEEDS_POLL: False},
    )
    await hass.async_block_till_done()

    assert grpc_config_entry.state is ConfigEntryState.LOADED
    assert setup_grpc_client.await_count == 2


async def test_stored_data_does_not_reload_the_entry(
    hass: HomeAssistant,
    grpc_config_entry: MockConfigEntry,
    setup_grpc_client: AsyncMock,
) -> None:
    """Refreshed keys are saved while the client reconnects: do not interrupt it."""
    await hass.config_entries.async_setup(grpc_config_entry.entry_id)
    hass.config_entries.async_update_entry(
        grpc_config_entry,
        data={**grpc_config_entry.data, CONF_FEATURE_UNAVAILABLE_REASONS: {"a": "b"}},
    )
    await hass.async_block_till_done()

    setup_grpc_client.assert_awaited_once()


async def test_missing_keys_ask_for_sign_in(
    hass: HomeAssistant,
    grpc_config_entry: MockConfigEntry,
    setup_grpc_client: AsyncMock,
) -> None:
    """Retrying cannot help an entry without keys."""
    setup_grpc_client.return_value = None

    await hass.config_entries.async_setup(grpc_config_entry.entry_id)
    await hass.async_block_till_done()

    assert grpc_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_failed_setup_closes_the_grpc_session(
    hass: HomeAssistant,
    grpc_config_entry: MockConfigEntry,
    setup_grpc_client: AsyncMock,
) -> None:
    """An error after connecting must not leave the session and its task behind."""
    with patch(
        "custom_components.bravia_quad._register_device",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await hass.config_entries.async_setup(grpc_config_entry.entry_id)

    assert grpc_config_entry.state is ConfigEntryState.SETUP_ERROR
    setup_grpc_client.return_value.async_disconnect.assert_awaited_once()


@pytest.mark.usefixtures("mock_bravia_http_client")
async def test_failed_setup_closes_the_tcp_connection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_bravia_quad_client: MagicMock,
) -> None:
    """The first state read runs with the listener already started."""
    mock_config_entry.add_to_hass(hass)
    mock_bravia_quad_client.async_fetch_all_states = AsyncMock(
        side_effect=ConnectionError("lost")
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_config_entry.reason == "Could not connect to 192.168.1.100: lost"
    mock_bravia_quad_client.async_disconnect.assert_awaited_once()


@pytest.mark.usefixtures("mock_bravia_http_client")
async def test_setup_retries_when_the_device_does_not_answer(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_bravia_quad_client: MagicMock,
) -> None:
    """An open port is not enough; every state would show a default value."""
    mock_config_entry.add_to_hass(hass)
    mock_bravia_quad_client.async_test_connection.return_value = False

    await hass.config_entries.async_setup(mock_config_entry.entry_id)

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    mock_bravia_quad_client.async_disconnect.assert_awaited_once()


async def _setup_platform(
    hass: HomeAssistant, entry: MockConfigEntry, platform: Platform
) -> None:
    """Set up *entry*; the caller keeps PLATFORMS patched for reloads."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.async_entity_ids(platform)


@pytest.mark.usefixtures("mock_bravia_http_client")
async def test_unload_removes_the_entities_before_it_disconnects(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_bravia_quad_client: MagicMock,
) -> None:
    """Otherwise the last state that Home Assistant saves is "unavailable"."""
    order: list[str] = []
    unload_platforms = hass.config_entries.async_unload_platforms

    async def unload(*args: Any) -> bool:
        result = await unload_platforms(*args)
        order.append("entities removed")
        return result

    mock_bravia_quad_client.async_disconnect.side_effect = lambda: order.append(
        "disconnected"
    )
    with patch("custom_components.bravia_quad.PLATFORMS", [Platform.SWITCH]):
        await _setup_platform(hass, mock_config_entry, Platform.SWITCH)
        with patch.object(hass.config_entries, "async_unload_platforms", unload):
            assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    assert order == ["entities removed", "disconnected"]


@pytest.mark.usefixtures("mock_bravia_http_client")
async def test_failed_unload_keeps_the_connection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_bravia_quad_client: MagicMock,
) -> None:
    """The entities that stay loaded still need their client."""
    with patch("custom_components.bravia_quad.PLATFORMS", [Platform.SWITCH]):
        await _setup_platform(hass, mock_config_entry, Platform.SWITCH)
        with patch.object(
            hass.config_entries, "async_unload_platforms", return_value=False
        ):
            assert not await async_unload_entry(hass, mock_config_entry)

        mock_bravia_quad_client.async_disconnect.assert_not_awaited()


@pytest.mark.usefixtures("mock_bravia_http_client")
async def test_detected_subwoofer_reloads_from_the_listener_task(
    hass: HomeAssistant,
    mock_config_entry_no_subwoofer: MockConfigEntry,
    mock_bravia_quad_client: MagicMock,
) -> None:
    """Disconnecting stops the listener task, which is where the reload starts."""
    entry = mock_config_entry_no_subwoofer
    listener: asyncio.Task[None] | None = None

    async def disconnect() -> None:
        # Same as sony_cisip2: cancel the listener task and wait for it.
        assert listener is not None
        listener.cancel()
        await asyncio.wait([listener], timeout=1)
        assert listener.done()

    mock_bravia_quad_client.async_disconnect.side_effect = disconnect
    with patch("custom_components.bravia_quad.PLATFORMS", [Platform.SELECT]):
        await _setup_platform(hass, entry, Platform.SELECT)
        notify = next(
            call.args[1]
            for call in (
                mock_bravia_quad_client.register_notification_callback.call_args_list
            )
            if call.args[0] == "main.bassstep"
        )

        async def listen() -> None:
            await asyncio.sleep(0)
            await notify("5")
            await asyncio.sleep(60)

        listener = hass.async_create_background_task(listen(), "listener")
        for _ in range(200):
            if mock_bravia_quad_client.async_connect.await_count == 2:
                break
            await asyncio.sleep(0.01)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED

    assert mock_bravia_quad_client.async_connect.await_count == 2
    assert entry.data[CONF_HAS_SUBWOOFER] is True
    assert not get_entity_id_by_unique_id_suffix(
        er.async_get(hass), "_bass_level_select"
    )
