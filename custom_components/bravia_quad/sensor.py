"""Sensor platform for Bravia Quad diagnostics and device details."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfTemperature

from .bravia_http_client import DeviceDetails
from .const import (
    FEATURE_360SSM,
    FEATURE_DESTINATION,
    FEATURE_DEVICE_NAME,
    FEATURE_DHCP,
    FEATURE_IP_ADDRESS,
    FEATURE_LANGUAGE,
    FEATURE_NETWORK_MODE,
    FEATURE_TEMPERATURE,
    FEATURE_TIMEZONE,
    FEATURE_VOICE_ZOOM_LEVEL,
    TRANSPORT_GRPC,
)
from .entity import (
    BraviaQuadNotificationMixin,
    entity_unique_id,
    get_device_info,
)
from .grpc_mapped_entities import mapped_sensor_entities
from .helpers import (
    GATED_CAPABILITY_SENSOR_SUFFIXES,
    GATED_HTTP_SENSOR_SUFFIXES,
    prune_gated_unique_id_suffixes,
    unique_id_suffixes_for_entities,
)
from .transport import GRPC_PATH_MAC_WIRED

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import BraviaQuadConfigEntry
    from .bravia_http_client import BraviaHttpClient
    from .bravia_quad_client import BraviaQuadClient

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=60)

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class BraviaHttpSensorDescription(SensorEntityDescription):
    """Describe a Bravia HTTP device details sensor."""

    value_fn: Callable[[DeviceDetails], str | None]


HTTP_SENSOR_DESCRIPTIONS: tuple[BraviaHttpSensorDescription, ...] = (
    BraviaHttpSensorDescription(
        key="internet",
        translation_key="internet",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.internet,
    ),
    BraviaHttpSensorDescription(
        key="ipv6_address",
        translation_key="ipv6_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda info: (
            info.ipv6_address.replace(",", "\n") if info.ipv6_address else None
        ),
    ),
    BraviaHttpSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda info: info.wifi_signal,
    ),
    BraviaHttpSensorDescription(
        key="mac_wired",
        translation_key="mac_wired",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda info: info.mac_wired,
    ),
    BraviaHttpSensorDescription(
        key="mac_wireless",
        translation_key="mac_wireless",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda info: info.mac_wireless,
    ),
)


def http_sensor_descriptions(
    *,
    transport: str,
    capability_paths: frozenset[str] | None,
) -> tuple[BraviaHttpSensorDescription, ...]:
    """
    HTTP diagnostic sensors for this device.

    When GetCapabilities is known and omits the wired-MAC gRPC path, skip the
    HTTP mac_wired sensor so models without a wired interface do not expose it.
    Soft-fallback (capability_paths is None) keeps HTTP wired MAC.
    """
    if (
        transport == TRANSPORT_GRPC
        and capability_paths is not None
        and GRPC_PATH_MAC_WIRED not in capability_paths
    ):
        return tuple(d for d in HTTP_SENSOR_DESCRIPTIONS if d.key != "mac_wired")
    return HTTP_SENSOR_DESCRIPTIONS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BraviaQuadConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Bravia Quad sensor entities."""
    data = entry.runtime_data

    entities: list[SensorEntity] = []
    capability_paths: frozenset[str] | None = None

    if data.transport == TRANSPORT_GRPC:
        if data.grpc_client is None:
            return
        capability_paths = data.grpc_client.capability_paths
        entities.extend(mapped_sensor_entities(data.grpc_client, entry))
    else:
        if data.tcp_client is None:
            return
        client = data.tcp_client
        entities.extend(
            [
                BraviaQuadTemperatureSensor(client, entry),
                BraviaQuadTimezoneSensor(client, entry),
                BraviaQuad360SsmSensor(client, entry),
                BraviaQuadVoiceZoomLevelSensor(client, entry),
                BraviaQuadNetworkModeSensor(client, entry),
                BraviaQuadIpAddressSensor(client, entry),
                BraviaQuadDeviceNameSensor(client, entry),
                BraviaQuadDestinationSensor(client, entry),
                BraviaQuadLanguageSensor(client, entry),
                BraviaQuadDhcpSensor(client, entry),
            ]
        )

    if data.http_client.reachable:
        entities.extend(
            BraviaHttpSensor(data.http_client, entry, desc)
            for desc in http_sensor_descriptions(
                transport=data.transport,
                capability_paths=capability_paths,
            )
        )

    prune_gated_unique_id_suffixes(
        hass,
        entry,
        "sensor",
        gated_suffixes=GATED_HTTP_SENSOR_SUFFIXES | GATED_CAPABILITY_SENSOR_SUFFIXES,
        created_suffixes=unique_id_suffixes_for_entities(entry, entities),
    )
    async_add_entities(entities, update_before_add=True)


class BraviaHttpSensor(SensorEntity):
    """A device details sensor backed by the HTTP management API."""

    entity_description: BraviaHttpSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        http_client: BraviaHttpClient,
        entry: BraviaQuadConfigEntry,
        description: BraviaHttpSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        self._http_client = http_client
        self.entity_description = description
        self._attr_unique_id = entity_unique_id(entry, description.key)
        self._attr_device_info = get_device_info(entry)

    async def async_update(self) -> None:
        """Fetch device details and update sensor value."""
        details = await self._http_client.async_get_device_details()
        if details == DeviceDetails():
            self._attr_available = False
            return
        self._attr_available = True
        self._attr_native_value = self.entity_description.value_fn(details)


class BraviaQuadTemperatureSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad internal temperature sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_should_poll = True
    _attr_translation_key = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _notification_feature = FEATURE_TEMPERATURE

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the temperature sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "temperature")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle temperature notification."""
        self._attr_native_value = _parse_temperature(value)
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update temperature state."""
        try:
            value = await self._client.async_get_temperature()
            self._attr_native_value = _parse_temperature(value)
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update temperature: %s", err)


def _parse_temperature(value: str | None) -> float | None:
    """Parse temperature from 'F:xxx,C:yyy' format to Celsius float."""
    if not value:
        return None
    try:
        for raw_part in value.split(","):
            part = raw_part.strip()
            if part.startswith("C:"):
                return float(part[2:])
    except (ValueError, IndexError):
        pass
    return None


class BraviaQuadTimezoneSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad timezone sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_translation_key = "timezone"
    _attr_entity_registry_enabled_default = False
    _notification_feature = FEATURE_TIMEZONE

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the timezone sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "timezone")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle timezone notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update timezone state."""
        try:
            self._attr_native_value = await self._client.async_get_timezone()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update timezone: %s", err)


class BraviaQuad360SsmSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad 360SSM sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_translation_key = "ssm_360"
    _attr_entity_registry_enabled_default = False
    _notification_feature = FEATURE_360SSM

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the 360SSM sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "360ssm")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle 360SSM notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update 360SSM state."""
        try:
            self._attr_native_value = await self._client.async_get_360ssm()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update 360SSM: %s", err)


class BraviaQuadVoiceZoomLevelSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad voice zoom level sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "voice_zoom_level"
    _notification_feature = FEATURE_VOICE_ZOOM_LEVEL

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the voice zoom level sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "voice_zoom_level")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle voice zoom level notification."""
        try:
            self._attr_native_value = int(value)
            self.async_write_ha_state()
        except (ValueError, TypeError):
            pass

    async def async_update(self) -> None:
        """Update voice zoom level."""
        try:
            self._attr_native_value = await self._client.async_get_voice_zoom_level()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update voice zoom level: %s", err)


class BraviaQuadNetworkModeSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad network mode sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_translation_key = "network_mode"
    _notification_feature = FEATURE_NETWORK_MODE

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the network mode sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "network_mode")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle network mode notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update network mode state."""
        try:
            self._attr_native_value = await self._client.async_get_network_mode()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update network mode: %s", err)


class BraviaQuadIpAddressSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad IP address sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_translation_key = "ip_address"
    _notification_feature = FEATURE_IP_ADDRESS

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the IP address sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "ip_address")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle IP address notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update IP address state."""
        try:
            self._attr_native_value = await self._client.async_get_ip_address()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update IP address: %s", err)


class BraviaQuadDeviceNameSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad device name sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_translation_key = "device_name"
    _notification_feature = FEATURE_DEVICE_NAME

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the device name sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "device_name")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle device name notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update device name state."""
        try:
            self._attr_native_value = await self._client.async_get_device_name()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update device name: %s", err)


class BraviaQuadDestinationSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad destination sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "destination"
    _notification_feature = FEATURE_DESTINATION

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the destination sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "destination")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle destination notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update destination state."""
        try:
            self._attr_native_value = await self._client.async_get_destination()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update destination: %s", err)


class BraviaQuadLanguageSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad language sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "language"
    _notification_feature = FEATURE_LANGUAGE

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the language sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "language")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle language notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update language state."""
        try:
            self._attr_native_value = await self._client.async_get_language()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update language: %s", err)


class BraviaQuadDhcpSensor(BraviaQuadNotificationMixin, SensorEntity):
    """Bravia Quad DHCP sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = True
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "dhcp"
    _notification_feature = FEATURE_DHCP

    def __init__(self, client: BraviaQuadClient, entry: ConfigEntry) -> None:
        """Initialize the DHCP sensor."""
        self._client = client
        self._attr_unique_id = entity_unique_id(entry, "dhcp")
        self._attr_native_value = None
        self._attr_device_info = get_device_info(entry)

    async def _on_notification(self, value: str) -> None:
        """Handle DHCP notification."""
        self._attr_native_value = value
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Update DHCP state."""
        try:
            self._attr_native_value = await self._client.async_get_dhcp()
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Failed to update DHCP: %s", err)
