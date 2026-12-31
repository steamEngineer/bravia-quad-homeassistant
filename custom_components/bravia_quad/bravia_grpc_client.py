"""Async Home Assistant wrapper for the Bravia gRPC client."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import socket
import time
from typing import TYPE_CHECKING, Any

from pybravia_connect import AuthError
from pybravia_connect import ConnectionError as BraviaConnectionError

from .bravia_connect_backend import BraviaConnectBackend
from .const import DEFAULT_GRPC_PORT, RECONNECT_INITIAL_DELAY, RECONNECT_MAX_DELAY
from .external_control import (
    ExternalControlEnsureResult,
    async_ensure_external_control_enabled,
)
from .grpc_mapping import (
    NOTIFY_ONLY_GRPC_PATHS,
    entity_critical_grpc_paths,
    mapping_allowed_by_capabilities,
    missing_entity_paths,
)
from .grpc_seeds_seed import SEEDS_SEED_PATHS, async_seed_from_seeds
from .grpc_tcp_seed import async_seed_notify_only_from_tcp
from .notify_state import NotifyStateUpdate, load_keys_from_file

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from homeassistant.core import HomeAssistant
    from pybravia_connect import CapabilityMeta

    ReconnectCallback = Callable[[], Awaitable[None]]
    RefreshKeysCallback = Callable[[], Awaitable[bool]]

_LOGGER = logging.getLogger(__name__)
_DOMAIN_LOGGER = logging.getLogger("custom_components.bravia_quad")

# Coalesce NoAudio/Normal bursts and give Seeds time to settle after app writes.
_SEEDS_NO_AUDIO_DEBOUNCE_S = 2.0
# Skip force-overwrite of paths HA just wrote (Seeds lags ~seconds behind exec).
_SEEDS_WRITE_GUARD_S = 5.0
_PATH_NO_AUDIO = "playback_control.no_audio"


def _session_lost_reason(last_rpc_error: str | None) -> str:
    """Human-readable reason when the notify stream drops."""
    if not last_rpc_error:
        return "notify stream ended (BRAVIA Connect may have taken over)"
    lowered = last_rpc_error.lower()
    if "too many ping" in lowered:
        return last_rpc_error
    if "unavailable" in lowered and not any(
        token in lowered
        for token in ("connection refused", "failed to connect", "settings timeout")
    ):
        return f"{last_rpc_error} (BRAVIA Connect may have taken over)"
    return last_rpc_error


class BraviaGrpcClientAsync:
    """Asyncio facade over pybravia-connect (runs blocking calls in executor)."""

    def __init__(
        self,
        host: str,
        *,
        port: int = DEFAULT_GRPC_PORT,
        device_id: str | None = None,
        key_id: str | None = None,
        session_key: str | None = None,
        hmac_key: str | None = None,
        debug: bool = False,
        session_keys_expires_at: int | None = None,
        seeds_poll: bool = False,
        credentials: dict[str, Any] | None = None,
        hass: HomeAssistant | None = None,
    ) -> None:
        """Initialize async gRPC client wrapper."""
        self.host = host
        self.port = port
        self.device_id = device_id
        self.key_id = key_id
        self.session_key = session_key
        self.hmac_key = hmac_key
        self.debug = debug
        self.session_keys_expires_at = session_keys_expires_at
        self.seeds_poll = seeds_poll
        self._credentials = dict(credentials or {})
        self._hass = hass
        self._client = BraviaConnectBackend()
        self._connected = False
        self._transport_error = False
        self._last_notify_at: float | None = None
        self._notify_task: asyncio.Task[None] | None = None
        self._notify_stop = asyncio.Event()
        # Serialize session-authenticated RPCs (ExecCommand + GetStates): each
        # does a fresh GetSessionRandom on the shared session, so if several run
        # concurrently -- a scene toggling multiple settings, or a write that
        # overlaps a reconnect state-seed -- the GetSessionRandom calls race and
        # crash the device's gRPC daemon (needs a power cycle to recover). One
        # session RPC at a time; they are near-instant, so this is imperceptible.
        self._session_lock = asyncio.Lock()
        # Rebuilding the session closes the channel under everyone else, so only
        # one rebuild runs at a time. The counter tells a caller that waited for
        # the lock that its broken session has already been dealt with.
        self._restore_lock = asyncio.Lock()
        self._session_generation = 0
        self._connect_failure_logged = False
        self._state_callbacks: list[Callable[[NotifyStateUpdate], None]] = []
        self._reconnect_callback: ReconnectCallback | None = None
        self._refresh_keys_callback: RefreshKeysCallback | None = None
        self._availability_callbacks: set[Callable[[bool], None]] = set()
        self.volume_step_interval: int = 0
        # None = ensure never ran (try TCP seed); False skips redundant connect.
        self._tcp_reachable: bool | None = None
        self._tcp_seed_skip_hint_logged: bool = False
        self._seeds_refresh_task: asyncio.Task[None] | None = None
        self._seeds_refresh_inflight: bool = False
        self._seeds_refresh_pending: bool = False
        # path → monotonic deadline; force Seeds must not overwrite until then.
        self._seeds_write_guard: dict[str, float] = {}
        self._feature_unavailable_reasons: dict[str, str] = {}
        self._persist_feature_reasons: (
            Callable[[dict[str, str]], Awaitable[None]] | None
        ) = None
        self._persist_feature_reasons_task: asyncio.Task[None] | None = None
        self._notify_restore_event = asyncio.Event()
        self._light_reconnect_event = asyncio.Event()
        self._session_replaced_event = asyncio.Event()

    def configure_feature_unavailable_persistence(
        self,
        initial: dict[str, Any] | None,
        persist: Callable[[dict[str, str]], Awaitable[None]],
    ) -> None:
        """Restore last-known feature block reasons across reload / GetStates none."""
        self._feature_unavailable_reasons = {
            str(path): str(reason)
            for path, reason in (initial or {}).items()
            if isinstance(path, str)
            and path.endswith(".unavailable_reason")
            and reason is not None
            and str(reason).lower() not in ("", "none")
        }
        self._persist_feature_reasons = persist

    def note_external_control_ensure(self, result: ExternalControlEnsureResult) -> None:
        """Record TCP reachability from the external-control ensure probe."""
        self._tcp_reachable = result.tcp_reachable

    @classmethod
    def from_keys_dict(
        cls, host: str, keys: dict[str, Any], **kwargs: Any
    ) -> BraviaGrpcClientAsync:
        """Build client from Sony Seeds keys JSON fields."""
        return cls(
            host,
            device_id=keys.get("device_id"),
            key_id=keys.get("key_id"),
            session_key=keys.get("session_key"),
            hmac_key=keys.get("hmac_key"),
            session_keys_expires_at=keys.get("session_keys_expires_at"),
            **kwargs,
        )

    @classmethod
    def from_keys_json(
        cls, host: str, keys_json: str, **kwargs: Any
    ) -> BraviaGrpcClientAsync:
        """Parse keys JSON string (config entry options)."""
        data = json.loads(keys_json)
        if not isinstance(data, dict):
            msg = "gRPC keys JSON must be an object"
            raise TypeError(msg)
        return cls.from_keys_dict(host, data, **kwargs)

    @staticmethod
    def parse_keys_file(path: str) -> dict[str, str]:
        """Load keys from JSON file (scripts/get_session_keys.py output)."""
        return load_keys_from_file(path)

    def add_state_callback(self, callback: Callable[[NotifyStateUpdate], None]) -> None:
        """Register callback for StartNotifyStates push updates."""
        self._state_callbacks.append(callback)

    def remove_state_callback(
        self, callback: Callable[[NotifyStateUpdate], None]
    ) -> None:
        """Unregister a StartNotifyStates push callback."""
        with contextlib.suppress(ValueError):
            self._state_callbacks.remove(callback)

    def set_reconnect_callback(self, callback: ReconnectCallback) -> None:
        """Run after a successful gRPC reconnect (e.g. refresh HA entity state)."""
        self._reconnect_callback = callback

    def set_refresh_keys_callback(self, callback: RefreshKeysCallback) -> None:
        """Run when authentication fails to refresh Sony Seeds session keys."""
        self._refresh_keys_callback = callback

    async def async_refresh_credentials(self) -> bool:
        """Refresh OAuth access token and gRPC session keys via the HA callback."""
        if self._refresh_keys_callback is None:
            return False
        return await self._refresh_keys_callback()

    def register_availability_callback(self, callback: Callable[[bool], None]) -> None:
        """Register a callback for gRPC session availability changes."""
        self._availability_callbacks.add(callback)

    def unregister_availability_callback(
        self, callback: Callable[[bool], None]
    ) -> None:
        """Unregister a gRPC session availability callback."""
        self._availability_callbacks.discard(callback)

    def _notify_availability(self, *, available: bool) -> None:
        """Notify entities when the gRPC session connects or drops."""
        for callback in tuple(self._availability_callbacks):
            try:
                callback(available)
            except Exception:
                _LOGGER.exception("Error in gRPC availability callback")

    def _set_connected(self, *, connected: bool) -> None:
        """Update connection flag and notify entities when availability changes."""
        if self._connected == connected:
            return
        self._connected = connected
        self._notify_availability(available=connected)

    def update_keys(self, keys: dict[str, Any]) -> None:
        """Replace Sony Seeds session key fields after OAuth refresh."""
        self.device_id = keys.get("device_id")
        self.key_id = keys.get("key_id")
        self.session_key = keys.get("session_key")
        self.hmac_key = keys.get("hmac_key")
        if keys.get("access_token"):
            self._credentials.update(keys)
        expires_at = keys.get("session_keys_expires_at")
        if expires_at is not None:
            self.session_keys_expires_at = int(expires_at)

    def _exec_failure_context(self, command_path: str) -> dict[str, Any]:
        """Session auth snapshot plus HA-side idle metadata for exec failures."""
        context = self._client.session_auth_snapshot()
        context["command_path"] = command_path
        context["key_id"] = self.key_id
        context["connected"] = self._connected
        if self.session_keys_expires_at is not None:
            context["session_keys_expires_at"] = self.session_keys_expires_at
            context["session_keys_expires_in_s"] = self.session_keys_expires_at - int(
                time.time()
            )
        if self._last_notify_at is not None:
            context["seconds_since_last_notify"] = round(
                time.monotonic() - self._last_notify_at, 1
            )
        return context

    def _trace_enabled(self) -> bool:
        """Integration option or HA logger DEBUG for bravia_quad."""
        return (
            self.debug
            or _LOGGER.isEnabledFor(logging.DEBUG)
            or _DOMAIN_LOGGER.isEnabledFor(logging.DEBUG)
        )

    def _debug(self, msg: str, *args: object) -> None:
        if not self._trace_enabled():
            return
        if self.debug:
            formatted = msg % args if args else msg
            _LOGGER.info("[gRPC debug] %s", formatted)
        else:
            _LOGGER.debug(msg, *args)

    @property
    def notify_state(self) -> dict[str, Any]:
        """Cached field-path values from the notify stream."""
        return self._client.notify_state

    @property
    def capability_paths(self) -> frozenset[str] | None:
        """Device-advertised path names from GetCapabilities, if fetched."""
        return self._client.capability_paths

    @property
    def capability_index(self) -> dict[str, CapabilityMeta] | None:
        """Per-path GetCapabilities metadata (type/min/max), if fetched."""
        return self._client.capability_index

    def is_int_capability(self, path: str) -> bool | None:
        """Return whether *path* is capability type int; None if unknown."""
        return self._client.is_int_capability(path)

    def int_range(self, path: str) -> tuple[int, int] | None:
        """Return capability min/max for an int path when both are present."""
        return self._client.int_range(path)

    def merge_notify_cache(self, updates: dict[str, Any]) -> None:
        """Merge values into the underlying notify cache (GetStates/TCP seed)."""
        self._client.update_notify_cache(updates)

    @property
    def is_connected(self) -> bool:
        """Return whether gRPC is connected and authenticated."""
        return self._connected

    @property
    def is_transport_error(self) -> bool:
        """Return True when the last connect failed because gRPC is unreachable."""
        return self._transport_error

    @property
    def last_rpc_error(self) -> str | None:
        """Return the most recent gRPC RPC error string, if any."""
        return self._client.last_rpc_error

    @staticmethod
    def _grpc_port_connect_ex(host: str, port: int) -> int | str:
        """Return connect_ex for the gRPC port (0 = listening)."""
        sock = socket.socket()
        sock.settimeout(1.5)
        try:
            return sock.connect_ex((host, port))
        except OSError as exc:
            return f"err:{type(exc).__name__}"
        finally:
            sock.close()

    async def async_connect(self) -> bool:
        """Connect and authenticate with Sony Seeds session keys."""
        self._transport_error = False
        self._set_connected(connected=False)

        if not self.device_id or not self.hmac_key:
            _LOGGER.error(
                "gRPC keys incomplete for %s:%s (need device_id and hmac_key)",
                self.host,
                self.port,
            )
            return False

        grpc_port_status = await asyncio.to_thread(
            self._grpc_port_connect_ex, self.host, self.port
        )
        if grpc_port_status == errno.ECONNREFUSED:
            self._transport_error = True
            self._log_connect_failure(
                "gRPC port %s:%s connection refused (device not listening; "
                "HTTP/TCP may still be reachable)",
                self.host,
                self.port,
            )
            return False

        try:
            await asyncio.to_thread(
                self._client.connect,
                self.host,
                self.port,
                keys={
                    "device_id": str(self.device_id),
                    "hmac_key": str(self.hmac_key),
                    "key_id": self.key_id,
                    "session_key": self.session_key,
                },
            )
        except BraviaConnectionError as err:
            self._transport_error = True
            self._log_connect_failure(
                "gRPC unavailable at %s:%s: %s", self.host, self.port, err
            )
            return False
        except AuthError as err:
            self._log_connect_failure(
                "gRPC authentication failed for %s:%s: %s", self.host, self.port, err
            )
            return False

        self._connect_failure_logged = False
        self._set_connected(connected=True)
        self._debug("Authenticated with %s:%s", self.host, self.port)
        return True

    def _log_connect_failure(self, msg: str, *args: object) -> None:
        """Warn on the first failed attempt only; the reconnect loop keeps trying."""
        level = logging.DEBUG if self._connect_failure_logged else logging.WARNING
        self._connect_failure_logged = True
        _LOGGER.log(level, msg, *args)

    def _cancel_seeds_refresh(self) -> None:
        """Cancel a pending debounced Seeds refresh."""
        self._seeds_refresh_pending = False
        task = self._seeds_refresh_task
        self._seeds_refresh_task = None
        if task is not None and not task.done():
            task.cancel()

    def _seeds_guarded_paths(self) -> frozenset[str]:
        """Paths HA wrote recently; exclude from force Seeds overwrite."""
        now = time.monotonic()
        expired = [p for p, until in self._seeds_write_guard.items() if now >= until]
        for path in expired:
            del self._seeds_write_guard[path]
        return frozenset(self._seeds_write_guard)

    def schedule_seeds_refresh(self) -> None:
        """Debounce a force Seeds refresh (no_audio / pipeline-reset signal)."""
        if (
            not self.seeds_poll
            or self._hass is None
            or not self._credentials.get("access_token")
        ):
            return
        if self._seeds_refresh_inflight:
            self._seeds_refresh_pending = True
            return
        self._cancel_seeds_refresh()
        self._seeds_refresh_task = asyncio.create_task(
            self._async_debounced_seeds_refresh()
        )

    async def _async_debounced_seeds_refresh(self) -> None:
        """Wait for debounce, then force-refresh Seeds into notify cache."""
        try:
            await asyncio.sleep(_SEEDS_NO_AUDIO_DEBOUNCE_S)
        except asyncio.CancelledError:
            return
        if (
            self._notify_stop.is_set()
            or not self.seeds_poll
            or self._hass is None
            or not self._credentials.get("access_token")
        ):
            return
        self._seeds_refresh_inflight = True
        self._seeds_refresh_pending = False
        try:
            self._debug("Seeds force-refresh after no_audio on %s", self.host)
            guarded = self._seeds_guarded_paths()
            paths = (
                None
                if not guarded
                else frozenset(p for p in SEEDS_SEED_PATHS if p not in guarded)
            )
            if paths is not None and not paths:
                updated = 0
            else:
                updated = await async_seed_from_seeds(
                    self._hass,
                    self._credentials,
                    self,
                    paths=paths,
                    force=True,
                )
            if updated:
                self._dispatch_snapshot_callbacks()
        finally:
            self._seeds_refresh_inflight = False
            self._seeds_refresh_task = None
            if self._seeds_refresh_pending and not self._notify_stop.is_set():
                self._seeds_refresh_pending = False
                self.schedule_seeds_refresh()

    async def async_disconnect(self) -> None:
        """Stop notify task and close channel."""
        self._notify_stop.set()
        self._notify_restore_event.set()
        self._light_reconnect_event.set()
        self._cancel_seeds_refresh()
        # Close first so that an RPC in flight fails instead of holding us up.
        await asyncio.to_thread(self._client.stop_notify)
        await asyncio.to_thread(self._client.close)
        if self._notify_task and not self._notify_task.done():
            self._notify_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._notify_task
        self._notify_task = None
        # A restore started by a failed command may have opened a new channel.
        async with self._restore_lock:
            await asyncio.to_thread(self._client.close)
        self._set_connected(connected=False)

    async def async_get_states(self) -> Any | None:
        """Fetch full device state snapshot."""
        if not self._connected:
            return None
        async with self._session_lock:
            return await asyncio.to_thread(self._client.get_states)

    async def async_fetch_capabilities(self) -> frozenset[str] | None:
        """
        Fetch GetCapabilities and cache path names for GetStates filtering.

        Soft-fail: returns None on error; bulk GetStates keeps the full HA list.
        """
        return await asyncio.to_thread(self._client.fetch_capabilities)

    async def async_get_states_dict(self) -> dict[str, Any] | None:
        """Fetch GetStatesWithAuth as parsed field-path dict."""
        if not self._connected:
            return None
        async with self._session_lock:
            return await asyncio.to_thread(self._client.get_states)

    async def async_get_states_single_path(self, path: str) -> Any | None:
        """Return one field from a signed single-path GetStates, or None."""
        if not self._connected:
            return None
        async with self._session_lock:
            result = await asyncio.to_thread(
                self._client.get_states_single_path,
                path,
            )
        if not result:
            return None
        return result.get(path)

    async def async_get_states_app_sequence(self) -> dict[str, Any] | None:
        """Bulk signed GetStates (library session lock; HA asyncio lock wraps)."""
        if not self._connected:
            return None
        async with self._session_lock:
            return await asyncio.to_thread(self._client.get_states)

    async def async_seed_notify_from_snapshot(self) -> int:
        """Merge GetStates snapshot into notify_state cache; return field count."""
        async with self._session_lock:
            snapshot = await asyncio.to_thread(self._client.get_states)
        if not snapshot:
            _LOGGER.warning("gRPC GetStates snapshot failed for %s", self.host)
            return 0
        self._client.update_notify_cache(snapshot)
        restored = self._client.apply_persisted_feature_unavailable_reasons(
            self._feature_unavailable_reasons
        )
        if restored:
            self._debug(
                "Restored %d persisted feature unavailable_reason values on %s",
                restored,
                self.host,
            )
        self._sync_feature_unavailable_reasons_from_cache()
        self._debug(
            "GetStates snapshot seeded %d fields on %s", len(snapshot), self.host
        )
        return len(snapshot)

    def _sync_feature_unavailable_reasons_from_cache(self) -> None:
        """Persist export of real reasons from notify_state (debounced)."""
        exported = self._client.export_feature_unavailable_reasons()
        if exported == self._feature_unavailable_reasons:
            return
        self._feature_unavailable_reasons = exported
        persist = self._persist_feature_reasons
        if persist is None or self._hass is None:
            return
        if (
            self._persist_feature_reasons_task is not None
            and not self._persist_feature_reasons_task.done()
        ):
            self._persist_feature_reasons_task.cancel()
        reasons = dict(self._feature_unavailable_reasons)

        async def _persist() -> None:
            await persist(reasons)

        self._persist_feature_reasons_task = self._hass.async_create_task(_persist())

    async def async_backfill_entity_paths(self) -> tuple[int, int, int]:
        """
        Supplemental single-path GetStates for entity paths still unset after bulk seed.

        Returns ``(bulk_resolved, notify_only_resolved, still_missing_count)``.
        """
        if not self._connected:
            return 0, 0, len(missing_entity_paths({}, self._client.capability_paths))

        notify_only_set = set(NOTIFY_ONLY_GRPC_PATHS)
        bulk_resolved = 0
        caps = self._client.capability_paths

        for path in sorted(entity_critical_grpc_paths()):
            if path in notify_only_set:
                continue
            if not mapping_allowed_by_capabilities(path, caps):
                continue
            if self._client.notify_state.get(path) is not None:
                continue
            # Per wire call only; Seeds/TCP seed below must not nest this lock.
            async with self._session_lock:
                result = await asyncio.to_thread(
                    self._client.get_states_single_path,
                    path,
                )
            if result and result.get(path) is not None:
                self._client.update_notify_cache(result)
                bulk_resolved += 1

        notify_only_resolved = 0
        if (
            self.seeds_poll
            and self._hass is not None
            and self._credentials.get("access_token")
        ):
            notify_only_resolved = await async_seed_from_seeds(
                self._hass,
                self._credentials,
                self,
            )
        elif self._tcp_reachable is False:
            notify_only_resolved = 0
            if not self._tcp_seed_skip_hint_logged:
                self._tcp_seed_skip_hint_logged = True
                _LOGGER.info(
                    "TCP control port unreachable on %s; notify-only settings "
                    "need Seeds cloud reads (enable in integration options) "
                    "or HA restore / last write",
                    self.host,
                )
        else:
            notify_only_resolved = await async_seed_notify_only_from_tcp(
                self.host, self
            )
        still_missing = len(missing_entity_paths(self._client.notify_state, caps))
        if bulk_resolved or notify_only_resolved:
            total = sum(
                1
                for p in entity_critical_grpc_paths()
                if mapping_allowed_by_capabilities(p, caps)
            )
            resolved = total - still_missing
            seed_source = "seeds-seed" if self.seeds_poll else "tcp-seed"
            _LOGGER.info(
                "gRPC entity path backfill on %s: %d/%d resolved "
                "(bulk single-path +%d, %s +%d, %d still missing)",
                self.host,
                resolved,
                total,
                bulk_resolved,
                seed_source,
                notify_only_resolved,
                still_missing,
            )
        elif still_missing:
            self._debug(
                "gRPC entity path backfill on %s: 0 resolved, %d still missing",
                self.host,
                still_missing,
            )
        return bulk_resolved, notify_only_resolved, still_missing

    def unresolved_entity_paths(self) -> frozenset[str]:
        """Entity paths still missing or ``None`` in notify_state."""
        return missing_entity_paths(
            self._client.notify_state, self._client.capability_paths
        )

    async def async_fetch_field_paths(self, paths: list[str]) -> int:
        """GetStates per path (skips notify-only paths the device rejects)."""
        if not self._connected or not paths:
            return 0
        notify_only = set(NOTIFY_ONLY_GRPC_PATHS)
        resolved = 0
        for path in paths:
            if path in notify_only:
                continue
            if self._client.notify_state.get(path) is not None:
                continue
            async with self._session_lock:
                snapshot = await asyncio.to_thread(
                    self._client.get_states_single_path,
                    path,
                )
            if snapshot and snapshot.get(path) is not None:
                self._client.update_notify_cache(snapshot)
                resolved += 1
        if resolved:
            self._debug(
                "GetStates supplemental fetch resolved %d paths on %s",
                resolved,
                self.host,
            )
        return resolved

    async def async_warmup_notify(
        self,
        missing_paths: frozenset[str] | None = None,
        timeout: float = 3.0,
    ) -> frozenset[str]:
        """
        Wait for StartNotifyStates to deliver values for unresolved entity paths.

        Returns paths still missing after *timeout* (empty when all resolved).
        """
        waiting = set(
            missing_paths
            if missing_paths is not None
            else self.unresolved_entity_paths()
        )
        if timeout <= 0 or not waiting:
            return frozenset(waiting)

        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline and waiting:
            waiting -= {
                path
                for path in waiting
                if self._client.notify_state.get(path) is not None
            }
            if not waiting:
                break
            await asyncio.sleep(0.05)

        still_missing = frozenset(waiting)
        if still_missing:
            self._debug(
                "gRPC notify warmup on %s: %d entity paths still unset after %.1fs",
                self.host,
                len(still_missing),
                timeout,
            )
        else:
            self._debug(
                "gRPC notify warmup on %s: all entity paths resolved within %.1fs",
                self.host,
                timeout,
            )
        return still_missing

    async def async_exec_command(
        self,
        command_path: str,
        *,
        value: int | None = None,
        string_value: str | None = None,
        int_value: int | None = None,
        bool_value: bool | None = None,
        restore_on_failure: bool = True,
    ) -> bool:
        """
        Execute ExecCommandWithAuth.

        A failed command usually means a stale session, so by default the session
        is rebuilt and the command retried once. Callers that already run inside
        a restore must pass ``restore_on_failure=False``.
        """
        if restore_on_failure and self._restore_lock.locked():
            # E.g. the next command of a scene: use the session being set up.
            async with self._restore_lock:
                pass
        if not self._connected:
            return False
        generation = self._session_generation

        def _run() -> bool:
            return self._client.exec_command(
                command_path,
                value,
                string_value,
                int_value=int_value,
                bool_value=bool_value,
            )

        self._debug(
            "ExecCommand %s value=%s string=%s int=%s bool=%s",
            command_path,
            value,
            string_value,
            int_value,
            bool_value,
        )
        # Serialize the GetSessionRandom + write against other session RPCs. Do
        # NOT hold it across _async_restore_session below (it runs session RPCs of
        # its own; asyncio.Lock is not reentrant -> deadlock).
        async with self._session_lock:
            ok = await asyncio.to_thread(_run)
        if ok:
            self._debug("ExecCommand %s -> True", command_path)
            # Trust exec cache for HA writes. Immediate Seeds force-refresh was
            # reverting entities: cloud lags (~seconds) and _sync_from_notify
            # after turn_on/off read the stale value. no_audio refresh picks up
            # app-side changes; guard the written path so that refresh cannot
            # stomp this write while Seeds catches up.
            if command_path in SEEDS_SEED_PATHS:
                self._seeds_write_guard[command_path] = (
                    time.monotonic() + _SEEDS_WRITE_GUARD_S
                )
        else:
            context = self._exec_failure_context(command_path)
            _LOGGER.warning(
                "ExecCommand %s failed (session may be stale): %s",
                command_path,
                context,
            )
            if restore_on_failure and await self._async_restore_session(generation):
                self._debug(
                    "ExecCommand %s retrying after session restore",
                    command_path,
                )
                async with self._session_lock:
                    ok = await asyncio.to_thread(_run)
                if ok:
                    self._debug("ExecCommand %s -> True after restore", command_path)
                else:
                    _LOGGER.warning(
                        "ExecCommand %s failed after session restore: %s",
                        command_path,
                        self._exec_failure_context(command_path),
                    )
        return ok

    async def async_exec_denormalized(
        self,
        command_path: str,
        kind: str,
        payload: bool | int | str | None,
    ) -> bool:
        """Execute ExecCommand using a denormalize_for_exec kind/payload pair."""
        if kind == "bool_value":
            if not isinstance(payload, bool):
                if payload is None:
                    return False
                bool_payload = bool(payload)
            else:
                bool_payload = payload
            return await self.async_exec_command(command_path, bool_value=bool_payload)
        if kind == "int_value":
            if payload is None:
                return False
            return await self.async_exec_command(command_path, int_value=int(payload))
        if kind == "string_value":
            if payload is None:
                return False
            return await self.async_exec_command(
                command_path, string_value=str(payload)
            )
        return False

    async def async_start_notify(self) -> None:
        """Start background connection manager (notify stream + auto-reconnect)."""
        if self._notify_task and not self._notify_task.done():
            return
        self._notify_stop.clear()
        self._notify_restore_event.clear()
        self._light_reconnect_event.clear()
        self._notify_task = asyncio.create_task(self._connection_manager())

    async def async_stop_notify(self) -> None:
        """Stop notify background task."""
        self._notify_stop.set()
        self._notify_restore_event.set()
        self._light_reconnect_event.set()
        self._cancel_seeds_refresh()
        await asyncio.to_thread(self._client.stop_notify)
        if self._notify_task:
            self._notify_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._notify_task
            self._notify_task = None

    async def _connection_manager(self) -> None:
        """Drive library notify; restore on lost, light seed on reconnect."""
        delay = RECONNECT_INITIAL_DELAY
        try:
            while not self._notify_stop.is_set():
                try:
                    if not self._connected:
                        self._debug("Restoring gRPC session to %s", self.host)
                        if not await self._async_restore_session(
                            self._session_generation
                        ):
                            self._debug(
                                "gRPC reconnect to %s failed; retry in %ds",
                                self.host,
                                delay,
                            )
                            await self._async_wait(delay)
                            delay = min(delay * 2, RECONNECT_MAX_DELAY)
                            continue
                        delay = RECONNECT_INITIAL_DELAY

                    if not await self._run_notify_bridge():
                        # Stopped, or a failed command already rebuilt the
                        # session: go round and attach to the new one.
                        continue

                    _LOGGER.warning(
                        "gRPC session lost on %s (%s); reconnect in %ds",
                        self.host,
                        _session_lost_reason(self.last_rpc_error),
                        delay,
                    )
                except Exception:
                    # This task is the only thing that brings the entities back.
                    _LOGGER.exception(
                        "Unexpected gRPC session error on %s; reconnect in %ds",
                        self.host,
                        delay,
                    )
                self._set_connected(connected=False)
                await asyncio.to_thread(self._client.stop_notify)
                await asyncio.to_thread(self._client.close)
                await self._async_wait(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
        except asyncio.CancelledError:
            self._notify_stop.set()
            await asyncio.to_thread(self._client.stop_notify)
            await asyncio.to_thread(self._client.close)
            _LOGGER.debug("gRPC connection manager cancelled for %s", self.host)
            raise

    async def _async_wait(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._notify_stop.wait(), timeout=seconds)

    async def _async_restore_session(self, broken_generation: int) -> bool:
        """
        Replace the session *broken_generation*; return whether one is up.

        Several commands can fail on the same stale session, and the connection
        manager may notice at the same moment. The first caller rebuilds it, the
        others wait and share the result.
        """
        async with self._restore_lock:
            if self._notify_stop.is_set():
                return False
            if broken_generation != self._session_generation:
                return self._connected
            try:
                restored = await self._async_rebuild_session()
            finally:
                self._session_generation += 1
                # The notify stream ended together with the old channel.
                self._session_replaced_event.set()

        if restored and self._reconnect_callback is not None:
            try:
                await self._reconnect_callback()
            except Exception:
                _LOGGER.exception("gRPC reconnect callback failed")
        return restored

    async def _async_rebuild_session(self) -> bool:
        """Reconnect, authenticate, snapshot seed, and refresh entity callbacks."""
        await asyncio.to_thread(self._client.stop_notify)
        await asyncio.to_thread(self._client.close)
        if not await self.async_connect():
            # Connection refused / unreachable is not a credentials problem.
            if self.is_transport_error:
                return False
            if self._refresh_keys_callback is not None:
                refreshed = await self._refresh_keys_callback()
                if refreshed and await self.async_connect():
                    pass
                else:
                    return False
            else:
                return False

        if self._notify_stop.is_set():
            return False

        await self.async_fetch_capabilities()

        ensure_result = await async_ensure_external_control_enabled(
            self.host, grpc_client=self
        )
        self.note_external_control_ensure(ensure_result)

        seeded = await self.async_seed_notify_from_snapshot()
        if seeded:
            _LOGGER.info(
                "gRPC reconnected to %s; seeded %d fields",
                self.host,
                seeded,
            )
        else:
            _LOGGER.warning(
                "gRPC reconnected to %s but GetStates seed failed", self.host
            )
        await self.async_backfill_entity_paths()
        self._dispatch_snapshot_callbacks()
        return True

    async def _async_light_reconnect(self) -> None:
        """Stream recovered without full auth loss: re-seed and refresh entities."""
        if self._notify_stop.is_set() or not self._connected:
            return
        seeded = await self.async_seed_notify_from_snapshot()
        if seeded:
            self._debug(
                "Notify stream recovered on %s; re-seeded %d fields",
                self.host,
                seeded,
            )
        await self.async_backfill_entity_paths()
        self._dispatch_snapshot_callbacks()

    def _dispatch_snapshot_callbacks(self) -> None:
        """Push cached notify_state to registered callbacks (post-reconnect refresh)."""
        for path, value in self._client.notify_state.items():
            if value is None:
                continue
            update = NotifyStateUpdate(path=path, value=value)
            for callback in self._state_callbacks:
                try:
                    callback(update)
                except Exception:
                    _LOGGER.exception("gRPC snapshot callback failed for %s", path)

    def dispatch_snapshot_callbacks(self) -> None:
        """Public entry: refresh entities from cached notify_state."""
        self._dispatch_snapshot_callbacks()

    async def _run_notify_bridge(self) -> bool:
        """
        Bridge library start_notify callbacks into the HA event loop.

        Returns True when the stream was lost and the session must be restored,
        False when the client is stopping or the session was replaced meanwhile.
        """
        loop = asyncio.get_running_loop()

        def on_delta(path: str, value: Any) -> None:
            update = NotifyStateUpdate(path=path, value=value)

            def _dispatch() -> None:
                if self._notify_stop.is_set():
                    return
                self._last_notify_at = time.monotonic()
                self._debug("Notify delta %s=%r", path, value)
                if path == _PATH_NO_AUDIO:
                    self.schedule_seeds_refresh()
                if path.endswith((".unavailable_reason", ".availability")):
                    self._sync_feature_unavailable_reasons_from_cache()
                for callback in self._state_callbacks:
                    try:
                        callback(update)
                    except Exception:
                        _LOGGER.exception("gRPC state callback failed")

            loop.call_soon_threadsafe(_dispatch)

        def on_connection_lost() -> None:
            loop.call_soon_threadsafe(self._notify_restore_event.set)

        def on_reconnect() -> None:
            loop.call_soon_threadsafe(self._light_reconnect_event.set)

        # Attach to a finished session, never to one that is being rebuilt.
        async with self._restore_lock:
            if self._notify_stop.is_set() or not self._connected:
                return False
            self._notify_restore_event.clear()
            self._light_reconnect_event.clear()
            self._session_replaced_event.clear()
            await asyncio.to_thread(
                self._client.start_notify,
                on_delta,
                on_connection_lost,
                on_reconnect,
            )

        while not self._notify_stop.is_set():
            await self._async_wait_for_any(
                self._notify_stop,
                self._session_replaced_event,
                self._notify_restore_event,
                self._light_reconnect_event,
            )
            if self._notify_stop.is_set():
                break
            if self._session_replaced_event.is_set():
                return False
            if self._notify_restore_event.is_set():
                await asyncio.to_thread(self._client.stop_notify)
                return True
            self._light_reconnect_event.clear()
            await self._async_light_reconnect()

        await asyncio.to_thread(self._client.stop_notify)
        return False

    @staticmethod
    async def _async_wait_for_any(*events: asyncio.Event) -> None:
        """Wait until one of *events* is set, without leaving waiters behind."""
        waiters = [asyncio.create_task(event.wait()) for event in events]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def async_iter_notifications(self) -> AsyncIterator[NotifyStateUpdate]:
        """Async iterator over state notifications (for scripts/tests)."""
        if not self._connected:
            return
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[NotifyStateUpdate | None] = asyncio.Queue()

        def on_delta(path: str, value: Any) -> None:
            loop.call_soon_threadsafe(
                queue.put_nowait, NotifyStateUpdate(path=path, value=value)
            )

        def on_connection_lost() -> None:
            loop.call_soon_threadsafe(queue.put_nowait, None)

        await asyncio.to_thread(
            self._client.start_notify,
            on_delta,
            on_connection_lost,
            None,
        )
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            await asyncio.to_thread(self._client.stop_notify)
