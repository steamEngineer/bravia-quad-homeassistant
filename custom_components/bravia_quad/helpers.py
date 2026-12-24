"""Shared helpers for Bravia Quad integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_HOST, CONF_MAC
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import RestoredExtraData

from .const import CONF_HAS_SUBWOOFER, DOMAIN

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.restore_state import RestoreEntity

    from .bravia_grpc_client import BraviaGrpcClientAsync
    from .grpc_mapped_entities import BraviaGrpcMappedSelect, BraviaGrpcMappedSwitch
    from .grpc_mapping import GrpcTcpMapping

_LOGGER = logging.getLogger(__name__)

# Entity unique_id suffixes that may be omitted by HTTP reachability or
# GetCapabilities gating. Used to prune stale registry rows on setup.
GATED_HTTP_SENSOR_SUFFIXES: frozenset[str] = frozenset(
    {
        "internet",
        "ipv6_address",
        "wifi_signal",
        "mac_wired",
        "mac_wireless",
    }
)
GATED_HTTP_UPDATE_SUFFIXES: frozenset[str] = frozenset({"firmware_update"})
GATED_CAPABILITY_SENSOR_SUFFIXES: frozenset[str] = frozenset(
    {
        "mac_wired",
        "battery_life_rl",
        "battery_life_rr",
    }
)
GATED_CAPABILITY_SELECT_SUFFIXES: frozenset[str] = frozenset(
    {
        "stereo_playback",
        "sw_phase",
    }
)
GATED_CAPABILITY_SWITCH_SUFFIXES: frozenset[str] = frozenset(
    {
        "center_speaker_mode",
        "mix_stage",
    }
)

# Extra restore data key holding the last good value of a notify-only entity.
_RESTORE_LAST_VALUE_KEY = "last_value"


async def async_apply_has_subwoofer(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    has_subwoofer: bool,
    reload: bool = False,
) -> bool:
    """
    Persist CONF_HAS_SUBWOOFER from topology detection.

    gRPC bass/subwoofer entities both exist and flip availability on link
    status, so this only updates entry data unless *reload* is True.
    Returns True when the stored flag changed.
    """
    if entry.data.get(CONF_HAS_SUBWOOFER) == has_subwoofer:
        return False

    _LOGGER.info(
        "Subwoofer detection result changed: %s -> %s",
        entry.data.get(CONF_HAS_SUBWOOFER),
        has_subwoofer,
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HAS_SUBWOOFER: has_subwoofer}
    )

    if not reload:
        return True

    if not await hass.config_entries.async_reload(entry.entry_id):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="reload_failed",
        )
    return True


def verify_feature_value[T: (str, int)](
    *,
    requested: T,
    actual: T | None,
    feature_label: str,
    valid_values: set[T] | None = None,
    mismatch_hint: str | None = None,
) -> T:
    """Raise HomeAssistantError if the device value differs from what was requested."""
    if actual is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="verify_read_failed",
            translation_placeholders={
                "feature": feature_label,
                "requested": str(requested),
            },
        )

    if valid_values is not None and actual not in valid_values:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="verify_unexpected_value",
            translation_placeholders={
                "feature": feature_label,
                "actual": str(actual),
            },
        )

    if actual != requested:
        placeholders: dict[str, str] = {
            "feature": feature_label,
            "requested": str(requested),
            "actual": str(actual),
        }
        if mismatch_hint:
            placeholders["hint"] = mismatch_hint
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="verify_value_mismatch_hint",
                translation_placeholders=placeholders,
            )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="verify_value_mismatch",
            translation_placeholders=placeholders,
        )

    return actual


def raise_set_rejected(feature_label: str, requested: str) -> None:
    """Raise HomeAssistantError when the device rejects a SET command."""
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="verify_set_rejected",
        translation_placeholders={
            "feature": feature_label,
            "requested": requested,
        },
    )


def require_unique_id(entry: ConfigEntry) -> str:
    """Return config entry unique_id or raise if missing."""
    if entry.unique_id is None:
        msg = (
            f"Config entry {entry.entry_id} has no unique_id. "
            "This indicates a bug in the config flow."
        )
        raise ValueError(msg)
    return entry.unique_id


def _legacy_keys(entry: ConfigEntry) -> set[str]:
    """Return legacy identifier keys that differ from the current unique_id."""
    target = entry.unique_id
    if target is None:
        return set()
    keys = {entry.entry_id, entry.data.get(CONF_HOST), entry.data.get(CONF_MAC)}
    return {key for key in keys if key and key != target}


def migrate_legacy_identifiers(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Migrate legacy device and entity identifiers to the current unique_id.

    Handles entry_id-based, IP-based, and MAC-based legacy formats, then
    strips the historical ``{DOMAIN}_`` entity unique_id prefix.
    """
    if entry.unique_id is None:
        return

    legacy_keys = _legacy_keys(entry)
    target_key = entry.unique_id
    for legacy_key in legacy_keys:
        _migrate_device(hass, entry.entry_id, legacy_key, target_key)
        _migrate_entities(hass, entry.entry_id, legacy_key, target_key)
    _migrate_domain_prefixed_entities(hass, entry.entry_id, target_key)


@callback
def async_get_entry_device(
    device_registry: dr.DeviceRegistry,
    config_entry_id: str,
    identifier: tuple[str, ...],
) -> dr.DeviceEntry | None:
    """
    Return the config entry's device that carries *identifier*, if any.

    ``DeviceRegistry.async_get_device`` is deprecated and goes away in Home
    Assistant 2027.8. Its replacement does not exist in every supported release,
    so look through the devices of the entry instead.
    """
    for device in dr.async_entries_for_config_entry(device_registry, config_entry_id):
        if identifier in device.identifiers:
            return device
    return None


def _migrate_device(
    hass: HomeAssistant, config_entry_id: str, legacy_key: str, target_key: str
) -> None:
    """Migrate device identifier from legacy_key to target_key format."""
    device_registry = dr.async_get(hass)

    old_identifier = (DOMAIN, legacy_key)
    new_identifier = (DOMAIN, target_key)

    # Find old device with legacy identifier
    old_device = async_get_entry_device(
        device_registry, config_entry_id, old_identifier
    )
    if old_device is None:
        return

    # Check if new device already exists
    new_device = async_get_entry_device(
        device_registry, config_entry_id, new_identifier
    )

    if new_device:
        # Both devices exist - remove the old one (entities already migrated)
        _LOGGER.debug("Removing legacy device %s (new device exists)", old_device.id)
        device_registry.async_remove_device(old_device.id)
    else:
        # Migrate the old device to new identifier
        _LOGGER.debug(
            "Migrating device identifier: %s -> %s",
            old_identifier,
            new_identifier,
        )
        device_registry.async_update_device(
            old_device.id,
            new_identifiers={new_identifier},
        )

    _LOGGER.info("Migrated device from legacy identifier format")


def _migrate_entities(
    hass: HomeAssistant, config_entry_id: str, legacy_key: str, target_key: str
) -> None:
    """Migrate entity unique_ids from legacy_key prefix to target_key prefix."""
    entity_registry = er.async_get(hass)
    # Historical formats: DOMAIN_legacy_suffix and (post-strip) legacy_suffix
    old_prefixes = (f"{DOMAIN}_{legacy_key}_", f"{legacy_key}_")
    new_prefix = f"{target_key}_"
    migrated_count = 0

    # Get all entities for this config entry
    entities = er.async_entries_for_config_entry(entity_registry, config_entry_id)

    for entity_entry in entities:
        if not entity_entry.unique_id:
            continue

        matched_prefix: str | None = None
        for old_prefix in old_prefixes:
            if entity_entry.unique_id.startswith(old_prefix):
                matched_prefix = old_prefix
                break
        if matched_prefix is None:
            continue

        # Build new unique_id by replacing the prefix
        suffix = entity_entry.unique_id[len(matched_prefix) :]
        new_unique_id = f"{new_prefix}{suffix}"
        if entity_entry.unique_id == new_unique_id:
            continue

        # Check if an entity with the new unique_id already exists
        existing = entity_registry.async_get_entity_id(
            entity_entry.domain,
            entity_entry.platform,
            new_unique_id,
        )

        if existing:
            # New entity exists, remove the old one
            _LOGGER.debug(
                "Removing duplicate legacy entity %s (new entity exists)",
                entity_entry.entity_id,
            )
            entity_registry.async_remove(entity_entry.entity_id)
        else:
            # Migrate to new unique_id
            _LOGGER.debug(
                "Migrating entity %s: %s -> %s",
                entity_entry.entity_id,
                entity_entry.unique_id,
                new_unique_id,
            )
            entity_registry.async_update_entity(
                entity_entry.entity_id, new_unique_id=new_unique_id
            )
        migrated_count += 1

    if migrated_count > 0:
        _LOGGER.info(
            "Migrated %d entities from legacy unique_id format", migrated_count
        )


def _migrate_domain_prefixed_entities(
    hass: HomeAssistant, config_entry_id: str, target_key: str
) -> None:
    """Strip historical ``{DOMAIN}_{target_key}_`` entity unique_id prefix."""
    entity_registry = er.async_get(hass)
    old_prefix = f"{DOMAIN}_{target_key}_"
    new_prefix = f"{target_key}_"
    migrated_count = 0

    entities = er.async_entries_for_config_entry(entity_registry, config_entry_id)
    for entity_entry in entities:
        if not entity_entry.unique_id or not entity_entry.unique_id.startswith(
            old_prefix
        ):
            continue

        suffix = entity_entry.unique_id[len(old_prefix) :]
        new_unique_id = f"{new_prefix}{suffix}"
        existing = entity_registry.async_get_entity_id(
            entity_entry.domain,
            entity_entry.platform,
            new_unique_id,
        )
        if existing:
            _LOGGER.debug(
                "Removing duplicate domain-prefixed entity %s",
                entity_entry.entity_id,
            )
            entity_registry.async_remove(entity_entry.entity_id)
        else:
            entity_registry.async_update_entity(
                entity_entry.entity_id, new_unique_id=new_unique_id
            )
        migrated_count += 1

    if migrated_count > 0:
        _LOGGER.info(
            "Migrated %d entities off domain-prefixed unique_id format",
            migrated_count,
        )


def remove_legacy_group_subdevices(
    device_registry: dr.DeviceRegistry, entry: ConfigEntry
) -> None:
    """Remove Bravia Connect-style sub-devices from a prior grouping experiment."""
    uid = require_unique_id(entry)
    for suffix in ("playback", "sound", "sync", "wireless", "hdmi", "system"):
        device = async_get_entry_device(
            device_registry, entry.entry_id, (DOMAIN, uid, suffix)
        )
        if device is not None:
            device_registry.async_remove_device(device.id)


def remove_legacy_input_select(
    entity_registry: er.EntityRegistry, entry: ConfigEntry
) -> None:
    """Remove standalone selects superseded by the media player."""
    uid = require_unique_id(entry)
    for suffix in ("input", "sound_effect"):
        for unique_id in (f"{uid}_{suffix}", f"{DOMAIN}_{uid}_{suffix}"):
            if entity_id := entity_registry.async_get_entity_id(
                "select", DOMAIN, unique_id
            ):
                entity_registry.async_remove(entity_id)


@callback
def remove_entities_by_unique_id_suffixes(
    entity_registry: er.EntityRegistry,
    entry: ConfigEntry,
    domain: str,
    suffixes: Iterable[str],
) -> None:
    """Remove registry rows for ``{entry_unique_id}_{suffix}`` on *domain*."""
    uid = require_unique_id(entry)
    for suffix in suffixes:
        if entity_id := entity_registry.async_get_entity_id(
            domain, DOMAIN, f"{uid}_{suffix}"
        ):
            entity_registry.async_remove(entity_id)


@callback
def prune_gated_unique_id_suffixes(
    hass: HomeAssistant,
    entry: ConfigEntry,
    domain: str,
    *,
    gated_suffixes: frozenset[str],
    created_suffixes: set[str],
) -> None:
    """
    Drop gated registry entities that this setup will not recreate.

    Home Assistant keeps entity-registry rows across reload when platforms omit
    them from ``async_add_entities``. Call after building the entity list and
    before adding, with the suffixes that may be intentionally absent.
    """
    stale = gated_suffixes - created_suffixes
    if not stale:
        return
    remove_entities_by_unique_id_suffixes(er.async_get(hass), entry, domain, stale)


def unique_id_suffixes_for_entities(
    entry: ConfigEntry, entities: Iterable[Entity]
) -> set[str]:
    """Return unique_id suffixes for constructed entities on this entry."""
    prefix = f"{require_unique_id(entry)}_"
    suffixes: set[str] = set()
    for entity in entities:
        unique_id = getattr(entity, "unique_id", None)
        if isinstance(unique_id, str) and unique_id.startswith(prefix):
            suffixes.add(unique_id.removeprefix(prefix))
    return suffixes


def last_value_restore_data(value: str | None) -> RestoredExtraData | None:
    """
    Return extra restore data that keeps *value*, the last good state.

    Home Assistant saves the entity state on unload and shutdown, but that is
    ``unavailable`` whenever the device is offline at that moment.
    """
    if not value:
        return None
    return RestoredExtraData({_RESTORE_LAST_VALUE_KEY: value})


async def _async_get_last_value(entity: RestoreEntity) -> str | None:
    """Return the last good state from the previous run, if any."""
    extra_data = await entity.async_get_last_extra_data()
    if extra_data is not None:
        value = extra_data.as_dict().get(_RESTORE_LAST_VALUE_KEY)
        if isinstance(value, str) and value:
            return value

    last_state = await entity.async_get_last_state()
    if last_state is None or last_state.state in ("unknown", "unavailable", ""):
        return None
    return last_state.state


def _coerce_select_option(value: Any, options: list[str]) -> str | None:
    """Map a notify/exec value to a select option."""
    if value is None:
        return None
    text = str(value)
    if text in options:
        return text
    lower_map = {opt.lower(): opt for opt in options}
    return lower_map.get(text.lower())


async def restore_last_select_option(
    entity: BraviaGrpcMappedSelect, options: list[str]
) -> bool:
    """Apply last HA state to a select when gRPC has no initial value."""
    last = await _async_get_last_value(entity)
    if last is None:
        return False
    if last not in options:
        options.append(last)
        entity._attr_options = options
    entity._attr_current_option = last
    entity.async_write_ha_state()
    return True


async def restore_last_switch_state(entity: BraviaGrpcMappedSwitch) -> bool:
    """Apply last HA on/off state when gRPC has no initial value."""
    last = await _async_get_last_value(entity)
    if last not in ("on", "off"):
        return False
    entity._attr_is_on = last == "on"
    entity.async_write_ha_state()
    return True


def _coerce_notify_bool(value: Any) -> bool | None:
    """Map a notify/Seeds/TCP cache value to on/off."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return None


async def restore_notify_only_switch(
    entity: BraviaGrpcMappedSwitch,
    grpc_client: BraviaGrpcClientAsync,
    grpc_path: str,
) -> bool:
    """
    Apply Seeds/TCP notify cache, else last HA on/off, for unreadable paths.

    Prefer a live seed already in ``notify_state`` over HA restore so a prior
    session cannot clobber Seeds/TCP backfill on reload.
    """
    cached = _coerce_notify_bool(grpc_client.notify_state.get(grpc_path))
    if cached is not None:
        entity._attr_is_on = cached
        return True

    last = await _async_get_last_value(entity)
    if last not in ("on", "off"):
        return False
    is_on = last == "on"
    entity._attr_is_on = is_on
    grpc_client.merge_notify_cache({grpc_path: is_on})
    return True


async def restore_notify_only_select(
    entity: BraviaGrpcMappedSelect,
    grpc_client: BraviaGrpcClientAsync,
    grpc_path: str,
    options: list[str],
    *,
    mapping: GrpcTcpMapping | None = None,
) -> bool:
    """
    Apply Seeds/TCP notify cache, else last HA option, for unreadable paths.

    Prefer a live seed already in ``notify_state`` over HA restore so a prior
    session cannot clobber Seeds/TCP backfill on reload.
    """
    option = _coerce_select_option(grpc_client.notify_state.get(grpc_path), options)
    from_cache = option is not None
    if option is None:
        option = await _async_get_last_value(entity)
    if option is None:
        return False
    if option not in options:
        options.append(option)
        entity._attr_options = options
    entity._attr_current_option = option
    if from_cache:
        return True
    if mapping is not None:
        from .grpc_value_normalize import denormalize_for_exec

        _, cache_value = denormalize_for_exec(mapping, option)
    else:
        cache_value = option
    if cache_value is not None:
        grpc_client.merge_notify_cache({grpc_path: cache_value})
    return True
