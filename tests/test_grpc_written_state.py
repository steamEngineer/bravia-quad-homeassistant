"""Tests for the state that gRPC entities show after Home Assistant wrote it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.exceptions import HomeAssistantError

from custom_components.bravia_quad.bravia_grpc_client import BraviaGrpcClientAsync
from custom_components.bravia_quad.grpc_mapped_entities import (
    mapped_number_entities,
    mapped_select_entities,
    mapped_switch_entities,
)
from custom_components.bravia_quad.grpc_media_player import (
    BraviaGrpcMediaPlayer,
    _parse_available_values,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from homeassistant.core import HomeAssistant


@pytest.fixture
def device() -> MagicMock:
    """Return the library call that writes to the device; it succeeds."""
    return MagicMock(return_value=True)


@pytest.fixture
def client(device: MagicMock) -> Generator[BraviaGrpcClientAsync]:
    """Return a connected client whose device never confirms a write."""
    client = BraviaGrpcClientAsync(
        "192.0.2.10",
        device_id="dev",
        key_id="kid",
        session_key="s" * 64,
        hmac_key="h" * 64,
    )
    client._connected = True
    with (
        patch.object(client._client, "exec_command", device),
        patch.object(client, "_async_restore_session", AsyncMock(return_value=False)),
    ):
        yield client


def _entity(
    hass: HomeAssistant, entities: list[Any], path: str, *, platform: str
) -> Any:
    """Return the entity for *path*, ready for direct calls."""
    entity = next(e for e in entities if getattr(e, "_grpc_path", None) == path)
    entity.hass = hass
    entity.entity_id = f"{platform}.test"
    entity.async_write_ha_state = MagicMock()
    return entity


@pytest.mark.parametrize(
    "path",
    [
        # Reported on the notify stream some time after the write.
        "sound_setting.night_mode",
        # Never reported by the device.
        "sound_setting.dsee_ultimate",
        "system_setting.earc",
        "system_setting.auto_standby",
        "system_setting.external_control",
    ],
)
async def test_switch_shows_the_written_state(
    hass: HomeAssistant,
    client: BraviaGrpcClientAsync,
    grpc_entry: MagicMock,
    path: str,
) -> None:
    """The switch must not fall back to the state from before the write."""
    client.merge_notify_cache({path: False})
    switch = _entity(
        hass, mapped_switch_entities(client, grpc_entry), path, platform="switch"
    )
    assert switch.is_on is False

    await switch.async_turn_on()
    assert switch.is_on is True

    await switch.async_turn_off()
    assert switch.is_on is False


async def test_rejected_write_keeps_the_state(
    hass: HomeAssistant,
    client: BraviaGrpcClientAsync,
    grpc_entry: MagicMock,
    device: MagicMock,
) -> None:
    """A write that the device refused must not be shown."""
    path = "sound_setting.night_mode"
    client.merge_notify_cache({path: False})
    switch = _entity(
        hass, mapped_switch_entities(client, grpc_entry), path, platform="switch"
    )
    device.return_value = False

    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()

    assert client.notify_state[path] is False
    assert switch.is_on is False


@pytest.mark.parametrize(
    ("path", "before", "option", "wire"),
    [
        ("speaker_sound_setting.360ssm_height", "mid", "high", "high"),
        ("speaker_sound_setting.sw_phase", "0,0", "0_180", "0,180"),
        ("sound_setting.volume.bass", "max", "min", "min"),
    ],
)
async def test_select_stores_the_device_value(
    hass: HomeAssistant,
    client: BraviaGrpcClientAsync,
    grpc_entry: MagicMock,
    path: str,
    before: str,
    option: str,
    wire: str,
) -> None:
    """The cache holds what the device uses, not the Home Assistant option."""
    client.merge_notify_cache({path: before})
    client._client._capability_paths = frozenset({path})
    select = _entity(
        hass, mapped_select_entities(client, grpc_entry), path, platform="select"
    )

    await select.async_select_option(option)

    assert select.current_option == option
    assert client.notify_state[path] == wire


async def test_number_shows_the_written_value(
    hass: HomeAssistant, client: BraviaGrpcClientAsync, grpc_entry: MagicMock
) -> None:
    """Numbers keep working without a merge of their own."""
    path = "sound_setting.volume.rear"
    client.merge_notify_cache({path: 2})
    number = _entity(
        hass, mapped_number_entities(client, grpc_entry), path, platform="number"
    )

    await number.async_set_native_value(-3)

    assert number.native_value == -3


async def test_device_answer_wins_over_the_written_value(
    client: BraviaGrpcClientAsync, device: MagicMock
) -> None:
    """The device may settle on another value than the one requested."""
    client.merge_notify_cache({"volume": 20})

    def write(*_args: Any, **_kwargs: Any) -> bool:
        client.merge_notify_cache({"volume": 35})
        return True

    device.side_effect = write

    assert await client.async_exec_denormalized("volume", "int_value", 50)
    assert client.notify_state["volume"] == 35


@pytest.fixture
def player(
    hass: HomeAssistant, client: BraviaGrpcClientAsync, grpc_entry: MagicMock
) -> BraviaGrpcMediaPlayer:
    """Return the media player of a soundbar that is on and at volume 40."""
    client.merge_notify_cache(
        {"power": True, "volume": 40, "playback_control.function": "tv"}
    )
    player = BraviaGrpcMediaPlayer(client, grpc_entry)
    player.hass = hass
    player.entity_id = "media_player.test"
    player.async_write_ha_state = MagicMock()
    return player


async def test_media_player_shows_the_written_power_state(
    player: BraviaGrpcMediaPlayer,
) -> None:
    """Turning the soundbar off shows it as off right away."""
    assert player.state == MediaPlayerState.ON

    await player.async_turn_off()

    assert player.state == MediaPlayerState.OFF


async def test_media_player_handles_an_update_once(
    player: BraviaGrpcMediaPlayer, client: BraviaGrpcClientAsync
) -> None:
    """The base class already registers the callback."""
    with patch.object(client, "async_fetch_field_paths", AsyncMock(return_value=0)):
        await player.async_added_to_hass()

    assert client._state_callbacks.count(player._grpc_state_callback) == 1


@pytest.mark.parametrize(("reported", "expected"), [(40, 0.4), (0, 0.0), (None, 0.0)])
async def test_media_player_confirms_a_volume_without_value(
    player: BraviaGrpcMediaPlayer,
    client: BraviaGrpcClientAsync,
    reported: int | None,
    expected: float,
) -> None:
    """An omitted value is zero only when the device says so."""
    with patch.object(
        client, "async_get_states_single_path", AsyncMock(return_value=reported)
    ) as read:
        await player._on_path_update("volume", None)

    read.assert_awaited_once_with("volume")
    assert player.volume_level == expected


def test_source_list_sent_as_json_uses_home_assistant_names() -> None:
    """Both list formats map to the same sources."""
    assert _parse_available_values('["tv", "hdmi", "airplay", "tv", ""]') == [
        "tv",
        "hdmi1",
        "airplay2",
    ]
    assert _parse_available_values("[]") is None
