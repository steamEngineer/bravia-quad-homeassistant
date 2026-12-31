"""Tests for polling while the soundbar is switched off at the mains."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.const import Platform

from custom_components.bravia_quad.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.fixture
def platforms() -> list[Platform]:
    """Return the platforms that poll the device every minute."""
    return [Platform.NUMBER, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]


@pytest.mark.usefixtures("init_integration_all")
async def test_failed_polls_do_not_fill_the_log(
    hass: HomeAssistant,
    platforms: list[Platform],
    mock_bravia_quad_client: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The client reports the lost connection once; that is enough."""
    for name in dir(mock_bravia_quad_client):
        if name.startswith("async_get_"):
            failing = AsyncMock(side_effect=ConnectionError("Not connected"))
            setattr(mock_bravia_quad_client, name, failing)
    polled = [
        entity
        for platform in platforms
        for entity in hass.data[platform].entities
        if entity.platform.platform_name == DOMAIN and entity.should_poll
    ]
    assert len(polled) > 10
    caplog.clear()

    for entity in polled:
        await entity.async_update()

    assert not [
        record.message
        for record in caplog.records
        if record.levelno > logging.DEBUG and DOMAIN in record.name
    ]
