"""Tests for notify-only gRPC entity restore (mapping-driven layer)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant, State
from pytest_homeassistant_custom_component.common import (
    MockEntityPlatform,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.bravia_quad.const import DOMAIN
from custom_components.bravia_quad.grpc_entity_registry import entity_spec_for_path
from custom_components.bravia_quad.grpc_mapped_entities import (
    BraviaGrpcMappedSelect,
    BraviaGrpcMappedSwitch,
    mapped_number_entities,
    mapped_select_entities,
    mapped_switch_entities,
)
from custom_components.bravia_quad.helpers import (
    last_value_restore_data,
    restore_notify_only_select,
    restore_notify_only_switch,
)

GRPC_PATH_DSEE = "sound_setting.dsee_ultimate"
GRPC_PATH_DIMMER = "system_setting.dimmer"
GRPC_PATH_HDMI_SIGNAL_FORMAT = "system_setting.hdmi_signal_format"
GRPC_PATH_DRC = "sound_setting.drc"
GRPC_PATH_AUTO_VOLUME = "sound_setting.auto_volume"
GRPC_PATH_DTS_DIALOG = "sound_setting.dts_dialog_control"
GRPC_PATH_SSM360_HEIGHT = "speaker_sound_setting.360ssm_height"
GRPC_PATH_EARC = "system_setting.earc"


def test_mapped_grpc_switch_and_select_factories_include_former_handcrafted(
    grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    switch_paths = {
        e._grpc_path for e in mapped_switch_entities(grpc_client, grpc_entry)
    }
    select_paths = {
        e._grpc_path for e in mapped_select_entities(grpc_client, grpc_entry)
    }
    number_paths = {
        e._grpc_path
        for e in mapped_number_entities(grpc_client, grpc_entry)
        if hasattr(e, "_grpc_path")
    }
    assert GRPC_PATH_DSEE in switch_paths
    assert GRPC_PATH_DTS_DIALOG not in switch_paths
    assert GRPC_PATH_DTS_DIALOG in number_paths
    assert GRPC_PATH_EARC in switch_paths
    assert GRPC_PATH_SSM360_HEIGHT in select_paths
    assert GRPC_PATH_DIMMER in select_paths
    assert "speaker_sound_setting.center_speaker_mode" in switch_paths
    assert GRPC_PATH_EARC not in select_paths


@pytest.mark.asyncio
async def test_restore_notify_only_switch_seeds_cache(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_DSEE)
    assert spec is not None
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    entity.entity_id = f"switch.{DOMAIN}_serial123_dsee_ultimate"
    entity.hass = hass
    entity._attr_is_on = None
    grpc_client.merge_notify_cache = MagicMock()

    mock_restore_cache(hass, [State(entity.entity_id, "on")])

    restored = await restore_notify_only_switch(entity, grpc_client, GRPC_PATH_DSEE)

    assert restored is True
    assert entity._attr_is_on is True
    grpc_client.merge_notify_cache.assert_called_once_with({GRPC_PATH_DSEE: True})


@pytest.mark.asyncio
async def test_restore_notify_only_earc_switch_seeds_cache(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_EARC)
    assert spec is not None
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    entity.entity_id = f"switch.{DOMAIN}_serial123_audio_return_channel"
    entity.hass = hass
    entity._attr_is_on = None
    grpc_client.merge_notify_cache = MagicMock()

    mock_restore_cache(hass, [State(entity.entity_id, "on")])

    restored = await restore_notify_only_switch(entity, grpc_client, GRPC_PATH_EARC)

    assert restored is True
    assert entity._attr_is_on is True
    grpc_client.merge_notify_cache.assert_called_once_with({GRPC_PATH_EARC: True})


@pytest.mark.asyncio
async def test_dsee_switch_restores_on_added_to_hass(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_DSEE)
    assert spec is not None
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    entity.entity_id = f"switch.{DOMAIN}_serial123_dsee_ultimate"
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {}

    mock_restore_cache(hass, [State(entity.entity_id, "off")])

    await entity.async_added_to_hass()

    assert entity._attr_is_on is False
    grpc_client.merge_notify_cache.assert_called_once_with({GRPC_PATH_DSEE: False})
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_ssm_height_restores_on_added_to_hass(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_SSM360_HEIGHT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_ssm_360_height"
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {}

    mock_restore_cache(hass, [State(entity.entity_id, "high")])

    await entity.async_added_to_hass()

    assert entity._attr_current_option == "high"
    grpc_client.merge_notify_cache.assert_called_once_with(
        {GRPC_PATH_SSM360_HEIGHT: "high"}
    )


@pytest.mark.asyncio
async def test_dimmer_restores_on_added_to_hass(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_DIMMER)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_display_brightness"
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {}

    mock_restore_cache(hass, [State(entity.entity_id, "dark")])

    await entity.async_added_to_hass()

    assert entity._attr_current_option == "dark"
    grpc_client.merge_notify_cache.assert_called_once_with({GRPC_PATH_DIMMER: "dark"})


@pytest.mark.asyncio
async def test_hdmi_signal_format_restores_on_added_to_hass(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_HDMI_SIGNAL_FORMAT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_hdmi_signal_format"
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {}

    mock_restore_cache(hass, [State(entity.entity_id, "enhanced_4k120_8k")])

    await entity.async_added_to_hass()

    assert entity._attr_current_option == "enhanced_4k120_8k"
    grpc_client.merge_notify_cache.assert_called_once_with(
        {GRPC_PATH_HDMI_SIGNAL_FORMAT: "enhanced_4k120_8k"}
    )


@pytest.mark.asyncio
async def test_restore_notify_only_select_seeds_cache(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_SSM360_HEIGHT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_ssm_360_height"
    entity.hass = hass
    grpc_client.merge_notify_cache = MagicMock()

    mock_restore_cache(hass, [State(entity.entity_id, "low")])

    restored = await restore_notify_only_select(
        entity, grpc_client, GRPC_PATH_SSM360_HEIGHT, entity._attr_options
    )

    assert restored is True
    assert entity._attr_current_option == "low"
    grpc_client.merge_notify_cache.assert_called_once_with(
        {GRPC_PATH_SSM360_HEIGHT: "low"}
    )


@pytest.mark.asyncio
async def test_last_good_value_wins_over_unavailable_state(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    """HA saves ``unavailable`` when the bar is offline at shutdown or unload."""
    spec = entity_spec_for_path(GRPC_PATH_SSM360_HEIGHT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_ssm_360_height"
    entity.hass = hass
    entity._attr_current_option = "mid"
    saved = entity.extra_restore_state_data
    assert saved is not None

    mock_restore_cache_with_extra_data(
        hass, [(State(entity.entity_id, "unavailable"), saved.as_dict())]
    )
    restarted = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    restarted.entity_id = entity.entity_id
    restarted.hass = hass

    assert await restore_notify_only_select(
        restarted, grpc_client, GRPC_PATH_SSM360_HEIGHT, restarted._attr_options
    )
    assert restarted._attr_current_option == "mid"


async def test_last_value_survives_reload_while_offline(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    """Reload with the bar offline: the entity comes back with its last value."""
    spec = entity_spec_for_path(GRPC_PATH_DSEE)
    assert spec is not None
    grpc_client.notify_state = {GRPC_PATH_DSEE: True}
    platform = MockEntityPlatform(hass, domain="switch", platform_name=DOMAIN)
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    await platform.async_add_entities([entity])
    entity_id = entity.entity_id
    assert hass.states.get(entity_id).state == "on"

    grpc_client.is_connected = False
    entity.async_write_ha_state()
    assert hass.states.get(entity_id).state == "unavailable"
    await platform.async_reset()

    grpc_client.is_connected = True
    grpc_client.notify_state = {}
    reloaded = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    await platform.async_add_entities([reloaded])

    assert reloaded.entity_id == entity_id
    assert hass.states.get(entity_id).state == "on"


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
async def test_restore_ignores_state_without_a_value(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock, state: str
) -> None:
    """Without a last good value there is nothing to restore."""
    spec = entity_spec_for_path(GRPC_PATH_SSM360_HEIGHT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_ssm_360_height"
    entity.hass = hass
    mock_restore_cache(hass, [State(entity.entity_id, state)])

    assert not await restore_notify_only_select(
        entity, grpc_client, GRPC_PATH_SSM360_HEIGHT, entity._attr_options
    )
    assert entity._attr_current_option is None


@pytest.mark.parametrize(
    ("path", "is_on", "expected"),
    [
        (GRPC_PATH_DSEE, True, {"last_value": "on"}),
        (GRPC_PATH_DSEE, False, {"last_value": "off"}),
        (GRPC_PATH_DSEE, None, None),
        # Readable path: the device reports the state itself after a restart.
        ("sound_setting.night_mode", True, None),
    ],
)
def test_switch_extra_restore_data(
    grpc_client: MagicMock,
    grpc_entry: MagicMock,
    path: str,
    is_on: bool | None,
    expected: dict[str, str] | None,
) -> None:
    """Only switches the device does not report back save their last value."""
    spec = entity_spec_for_path(path)
    assert spec is not None
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    entity._attr_is_on = is_on

    data = entity.extra_restore_state_data

    assert (data.as_dict() if data else None) == expected


def test_last_value_restore_data_skips_empty_values() -> None:
    """No extra data without a value, so HA falls back to the saved state."""
    assert last_value_restore_data(None) is None
    assert last_value_restore_data("") is None


@pytest.mark.asyncio
async def test_restore_notify_only_select_falls_back_to_notify_cache(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_SSM360_HEIGHT)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_ssm_360_height"
    entity.hass = hass
    entity._attr_current_option = None
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {GRPC_PATH_SSM360_HEIGHT: "high"}

    restored = await restore_notify_only_select(
        entity, grpc_client, GRPC_PATH_SSM360_HEIGHT, entity._attr_options
    )

    assert restored is True
    assert entity._attr_current_option == "high"
    grpc_client.merge_notify_cache.assert_not_called()


@pytest.mark.asyncio
async def test_restore_notify_only_select_prefers_notify_cache_over_ha(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    """Seeds/TCP seed must win over stale HA restore (Locutus8 #122 DRC case)."""
    spec = entity_spec_for_path(GRPC_PATH_DRC)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_drc"
    entity.hass = hass
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {GRPC_PATH_DRC: "on"}

    mock_restore_cache(hass, [State(entity.entity_id, "auto")])

    restored = await restore_notify_only_select(
        entity, grpc_client, GRPC_PATH_DRC, entity._attr_options
    )

    assert restored is True
    assert entity._attr_current_option == "on"
    grpc_client.merge_notify_cache.assert_not_called()


@pytest.mark.asyncio
async def test_restore_notify_only_dimmer_prefers_notify_cache_over_ha(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    spec = entity_spec_for_path(GRPC_PATH_DIMMER)
    assert spec is not None
    entity = BraviaGrpcMappedSelect(grpc_client, grpc_entry, spec)
    entity.entity_id = f"select.{DOMAIN}_serial123_display_brightness"
    entity.hass = hass
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {GRPC_PATH_DIMMER: "dark"}

    mock_restore_cache(hass, [State(entity.entity_id, "bright")])

    restored = await restore_notify_only_select(
        entity, grpc_client, GRPC_PATH_DIMMER, entity._attr_options
    )

    assert restored is True
    assert entity._attr_current_option == "dark"
    grpc_client.merge_notify_cache.assert_not_called()


@pytest.mark.asyncio
async def test_restore_notify_only_switch_prefers_notify_cache_over_ha(
    hass: HomeAssistant, grpc_client: MagicMock, grpc_entry: MagicMock
) -> None:
    """Auto Volume Seeds seed must win over stale HA restore."""
    spec = entity_spec_for_path(GRPC_PATH_AUTO_VOLUME)
    assert spec is not None
    entity = BraviaGrpcMappedSwitch(grpc_client, grpc_entry, spec)
    entity.entity_id = f"switch.{DOMAIN}_serial123_advanced_auto_volume"
    entity.hass = hass
    grpc_client.merge_notify_cache = MagicMock()
    grpc_client.notify_state = {GRPC_PATH_AUTO_VOLUME: False}

    mock_restore_cache(hass, [State(entity.entity_id, "on")])

    restored = await restore_notify_only_switch(
        entity, grpc_client, GRPC_PATH_AUTO_VOLUME
    )

    assert restored is True
    assert entity._attr_is_on is False
    grpc_client.merge_notify_cache.assert_not_called()
