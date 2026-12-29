"""Coordinator for one PC: receives the data stream, switches routes and reconnects."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthenticationError, WhatClient
from .const import DOMAIN, ReadingContext
from .protocol import ProtocolError, StreamFrame
from .connection_health import ConnectionHealth, failure_reason
from .icue_protocol import IcueIndex
from .voicemeeter_protocol import index_controls as index_voicemeeter_controls

_LOGGER = logging.getLogger(__name__)
TRANSPORT_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ConnectionError, ProtocolError)
_READING_BATCH = 128


class WhatCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.entry = entry
        self._grant_options = self._route_options = entry.options
        self._applied_options = dict(entry.options)
        self._applied_entry_data = dict(entry.data)
        self._connection_revision = ""
        self.health = ConnectionHealth(hass, entry)
        self.client = self._new_client()
        self.hello: dict = {}
        self.readings: dict[str, dict] = {}
        from .entity_maintenance import EntityMaintenance
        self.entity_maintenance = EntityMaintenance(self)
        self._task: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None
        self._remote_queue = asyncio.Queue(maxsize=1)
        self._remote_done = None
        self._stopping = False
        self._route_closing = False
        self.transport = "local"
        self._remote_offering = False
        self._probe_task = None
        self._mqtt_task = None
        self._mqtt_preferred = entry.options.get("preferred_transport") == "mqtt"
        self._mqtt_requested = self._mqtt_preferred
        self._reauth_required = False
        self._stream_ended = False
        self.connection_started = None
        self.connected_since = None
        self.last_seen = None
        self.reading_counts = {"published_entities": 0, "unavailable_readings": 0, "beacn_unavailable_controls": 0}
        self._device_version = None
        self._last_debug_summary = 0
        self.parent_device_id = None
        # Per-frame change hints read by entities to skip unchanged state writes.
        self.changed_modules: set[str] = set()
        self.changed_ids: set[str] = set()
        self.added_ids: set[str] = set()
        self._reading_listeners = {}
        self._remove_reading_group = None
        self._notifying_ids = None
        self._bulk_ids = None
        self.force_entity_update = True
        self.installation_connections: dict[str, dict] = {}
        self.voicemeeter_controls: dict = {}
        self.beacn_controls = {}
        self.beacn_topology = frozenset()
        self.icue_index = IcueIndex()
        self.media_updated_at = None
        # The image entity supplies this PC's current proxy URL to the media player.
        self.album_art_entity_id: str | None = None
        self.album_art_picture: str | None = None
        self.last_snapshot_received = None
        # None until the first frame sets a baseline; see _accept_notification_events.
        self._notification_events: dict[str, float] | None = None

    @callback
    def async_add_listener(self, update_callback, context=None):
        if not isinstance(context, ReadingContext):
            return super().async_add_listener(update_callback, context)
        if self._remove_reading_group is None:
            self._remove_reading_group = super().async_add_listener(self._notify_readings)
        key = object()
        self._reading_listeners.setdefault(context, {})[key] = update_callback

        def remove():
            callbacks = self._reading_listeners[context]
            del callbacks[key]
            if not callbacks:
                del self._reading_listeners[context]
            if not self._reading_listeners:
                self._remove_reading_group()
                self._remove_reading_group = None

        return remove

    @callback
    def _notify_readings(self):
        ids = self._reading_listeners if self._notifying_ids is None else self._notifying_ids
        if self._bulk_ids is not None and len(ids) > _READING_BATCH:
            self._bulk_ids.extend(key for key in ids if key in self._reading_listeners)
            return
        self._write_readings(ids)

    def _write_readings(self, ids):
        callbacks = [fn for key in ids for fn in self._reading_listeners.get(key, {}).values()]
        for fn in callbacks:
            try:
                fn()
            except Exception:
                _LOGGER.exception("WHAT %s: reading update failed", self.entry.unique_id)

    async def _stream_update(self, update, *args, **kwargs):
        """Yield during a large refresh, before the next frame can replace its values."""
        ids = []
        self._bulk_ids = ids
        try:
            update(*args, **kwargs)
        finally:
            self._bulk_ids = None
        offset = 0
        try:
            while offset < len(ids):
                self._write_readings(ids[offset:offset + _READING_BATCH])
                offset += _READING_BATCH
                if offset < len(ids):
                    await asyncio.sleep(0)
        finally:
            # A new transport may cancel the reader partway through this frame.
            # Its first snapshot compares against the already accepted data.
            if offset < len(ids) and not self._stopping:
                self._write_readings(ids[offset:])

    @callback
    def async_update_listeners(self, *, only_context=None) -> None:
        """Notify matching entities, even if one of them raises."""
        for update_callback, context in list(getattr(self, "_listeners", {}).values()):
            if only_context is not None and context is not only_context:
                continue
            try:
                update_callback()
            except Exception:
                _LOGGER.exception("WHAT %s: entity update failed", self.entry.unique_id)

    def async_set_update_error(self, err):
        self.connection_started = None
        self.connected_since = None
        super().async_set_update_error(err)

    def _accept_notification_events(self, data):
        events = data.get("notifications", {}).get("events", [])
        seen = self._notification_events
        received_at = time.monotonic()
        if seen is None:
            # Loading/reloading HA establishes a baseline, so stored action frames
            # cannot replay an automation. Transport handovers keep this same cache.
            self._notification_events = {event["id"]: received_at for event in events}
            return
        # The event and frame timestamps use the same PC clock. Comparing
        # them with HA's clock silently drops valid clicks when clocks differ.
        now = data.get("sent_at", time.time())
        for event in events:
            if event["id"] in seen:
                continue
            seen[event["id"]] = received_at
            if (not data.get("controls", {}).get("notifications_enabled", False)
                    or not now - 60 <= event["created"] <= now + 5):
                continue
            self.hass.bus.async_fire("what_notification_action", {
                "device_id": self.parent_device_id,
                "pc_id": self.entry.unique_id,
                "event_id": event["id"],
                "notification_id": event["notification_id"],
                "action": event["action"],
                "reply": event["reply"],
            })
            _LOGGER.debug("WHAT %s: received a notification action", self.entry.unique_id)
        self._notification_events = dict(list(
            (key, received) for key, received in seen.items() if received >= received_at - 120
        )[-256:])

    def _accept(self, data: dict, *, activated=False) -> None:
        if activated and "connection_config" not in data:
            # Legacy peers can switch without a connection_config snapshot.
            self._mqtt_requested = self._mqtt_preferred = self.transport == "mqtt"
        if activated or not self.last_update_success or self.health.active_route != self.transport:
            self.health.recovered(self.transport)
        self._accept_notification_events(data)
        if self.connection_started is None:
            self.connection_started = time.monotonic()
            self.connected_since = datetime.now(timezone.utc)
        old = self.data or {}
        self.changed_modules = {
            key for key in old.keys() | data.keys()
            if key != "sensors" and old.get(key) != data.get(key)
        }
        previous = (self.data or {}).get("controls", {}).get("values", {})
        current = data.get("controls", {}).get("values", {})
        if (
            current.get("win_media_position") != previous.get("win_media_position")
            or current.get("win_media_state") != previous.get("win_media_state")
        ):
            self.media_updated_at = datetime.now(timezone.utc)
        readings = data.readings if isinstance(data, StreamFrame) else {row["id"]: row for row in data["sensors"]}
        incremental = (
            isinstance(data, StreamFrame)
            and data.baseline is self.readings
            and data.changed_ids is not None
        )
        def unavailable(row):
            return row is not None and (not row["available"] or row["value"] is None)

        if incremental:
            self.changed_ids = data.changed_ids
            unavailable_count = self.reading_counts["unavailable_readings"] + sum(
                unavailable(readings.get(key)) - unavailable(self.readings.get(key)) for key in self.changed_ids
            )
        else:
            # A new transport/full snapshot must compare against the current HA state.
            self.changed_ids = {
                key for key in readings.keys() | self.readings.keys()
                if readings.get(key) != self.readings.get(key)
            }
            unavailable_count = sum(unavailable(row) for row in readings.values())
        # A replacement can keep its ID while moving between sensor and
        # binary_sensor. Each platform already remembers its own entities.
        self.added_ids = {
            key for key in self.changed_ids
            if key in readings and (
                key not in self.readings
                or (readings[key].get("kind") == "binary") != (self.readings[key].get("kind") == "binary")
            )
        }
        self.force_entity_update = not self.last_update_success
        self.readings = readings
        self.installation_connections = {row["id"]: row for row in data.get("connections", [])}
        if "voicemeeter" in self.changed_modules:
            self.voicemeeter_controls = index_voicemeeter_controls(data.get("voicemeeter", {}))
        unavailable_controls = self.reading_counts["beacn_unavailable_controls"]
        controls = data.get("beacn", {}).get("controls", ())
        if "beacn" in self.changed_modules and controls != old.get("beacn", {}).get("controls", ()):
            self.beacn_controls = {row["id"]: row for row in controls}
            topology = frozenset((row["kind"], row["id"]) for row in controls)
            if self.beacn_topology != topology:
                self.beacn_topology = topology
            unavailable_controls = sum(not row["available"] for row in controls)
        devices = data.get("icue", {}).get("devices", ())
        if "icue" in self.changed_modules and devices != old.get("icue", {}).get("devices", ()):
            index = IcueIndex(devices)
            if index.topology == self.icue_index.topology:
                index.topology = self.icue_index.topology
            self.icue_index = index
        self.reading_counts = {
            "published_entities": len(readings),
            "unavailable_readings": unavailable_count,
            "beacn_unavailable_controls": unavailable_controls,
        }
        self.last_snapshot_received = time.monotonic()
        self._route_closing = False
        self.last_seen = datetime.now(timezone.utc)
        self._update_device_version()
        self._notifying_ids = None if self.force_entity_update else self.changed_ids
        try:
            self.async_set_updated_data(data)
        finally:
            self._notifying_ids = None
        try:
            self.entity_maintenance.receive(data.get("entity_cleanup"))
        except Exception:
            _LOGGER.exception("WHAT %s: could not handle an entity cleanup request", self.entry.unique_id)
        self._sync_connection_options(data)
        if _LOGGER.isEnabledFor(logging.DEBUG) and self.last_snapshot_received - self._last_debug_summary >= 60:
            self._last_debug_summary = self.last_snapshot_received
            _LOGGER.debug("WHAT %s: %s stream healthy, %d readings, %d unavailable, %d changed",
                          self.entry.unique_id, self.transport, len(readings),
                          self.reading_counts["unavailable_readings"], len(self.changed_ids))

    def _update_device_version(self):
        """Refresh existing PC/module devices when an upgraded app reconnects."""
        version = self.hello.get("app_version")
        if not getattr(self, "parent_device_id", None) or not version or version == self._device_version:
            return
        from homeassistant.helpers import device_registry as dr
        registry = dr.async_get(self.hass)
        pc = self.entry.unique_id
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            if any(domain == DOMAIN and (identifier == pc or identifier.startswith(pc + "_module_"))
                   for domain, identifier in device.identifiers):
                if device.sw_version != version:
                    registry.async_update_device(device.id, sw_version=version)
        self._device_version = version

    def _sync_connection_options(self, data):
        config = data.get("connection_config")
        if config is not None:
            self._sync_transport_configuration(config)
            return
        choices = data.get("connection_options")
        if choices is None:
            return
        options = dict(self.entry.options)
        for key, enabled in choices.items():
            # Enabling another route requires the certificate-pinned local pairing.
            # An authenticated remote route can still revoke its existing permission.
            if (self.transport == "local" or not enabled) and options.get(key, False) != enabled:
                options[key] = enabled
        if options != self.entry.options:
            self.hass.config_entries.async_update_entry(self.entry, options=options)

    def _sync_transport_configuration(self, config):
        """Apply PC-selected routes over the existing authenticated pairing, without a reload."""
        # A manual re-pair or credential change must still reload the entry.
        # Do not let an in-flight frame overwrite it or suppress its listener.
        if not self.configuration_is_applied():
            return
        changed = self._connection_revision != config["revision"]
        self._connection_revision = config["revision"]
        options = dict(self.entry.options)
        # The active peer advertises the requested route during verification.
        # Prepare the alternate without losing recovery on the working route
        # if HA restarts before activation or rollback.
        self._mqtt_requested = config["preferred"] == "mqtt"
        self._mqtt_preferred = self.transport == "mqtt" and config["mqtt_enabled"]
        options.update(remote_enabled=config["remote_enabled"], mqtt_enabled=config["mqtt_enabled"],
                       preferred_transport="mqtt" if self._mqtt_preferred else "api")
        data = dict(self.entry.data)
        source = options.get("direct_address_source")
        if source is None and data.get("host") == "localhost":
            # Older entries with no saved address distinguish MQTT pairing from
            # an explicitly empty API address in their existing route choices.
            previous = self.entry.options
            learn = previous.get("mqtt_enabled") and not previous.get("remote_enabled")
            source = options["direct_address_source"] = "learned" if learn else "disabled"
        if source == "learned" and config["direct_host"] and config["fingerprint"] == data.get("fingerprint"):
            data.update(host=config["direct_host"], port=config["direct_port"])
            options["direct_enabled"] = True
        elif source == "disabled":
            options["direct_enabled"] = False
        self._applied_options = options
        self._applied_entry_data = data
        if options != self.entry.options or data != self.entry.data:
            # Only this synchronous route-only update may preserve a Desktop
            # revision. A grant edit (even revoke then restore) gets a new
            # identity, including when it happened before this route switch.
            grants = self._desktop_permissions()
            self.hass.config_entries.async_update_entry(self.entry, options=options, data=data)
            self._grant_options, self._route_options = grants, self.entry.options
        if self._task is not None:
            self._start_route_watchers(retry_mqtt=changed)

    def configuration_is_applied(self):
        return (self.entry.options == self._applied_options
                and self.entry.data == self._applied_entry_data)

    def _start_route_watchers(self, retry_mqtt=False):
        # The stream can deliver one last configuration while async_stop waits
        # for a cancelled watcher to release its subscription or socket.
        if self._stopping:
            return
        if self.entry.options.get("direct_enabled", True) and (self._probe_task is None or self._probe_task.done()):
            self._probe_task = self.hass.async_create_background_task(self._probe_local(), "WHAT local preference")
        if self.entry.options.get("mqtt_enabled", False) and (self._mqtt_task is None or (retry_mqtt and self._mqtt_task.done())):
            from .mqtt_transport import watch_mqtt
            self._mqtt_task = self.hass.async_create_background_task(watch_mqtt(self), "WHAT MQTT handover")
            self._mqtt_task.add_done_callback(self._mqtt_watcher_finished)
        elif not self.entry.options.get("mqtt_enabled", False) and self._mqtt_task:
            self._mqtt_task.cancel()

    def _mqtt_watcher_finished(self, task):
        # A quick disable/enable can happen while cancellation is still closing
        # the subscription. Wait until the previous watcher has released it.
        if task.cancelled() and self._mqtt_task is task and not self._stopping:
            self._mqtt_task = None
            self._start_route_watchers()

    async def async_command(self, action: str, permission: str, value=None) -> None:
        if (
            not self.last_update_success
            or not (self.data or {}).get("controls", {}).get("permissions", {}).get(permission)
        ):
            raise HomeAssistantError(
                "Enable this remote control on the PC's Modules page first",
                translation_domain="what",
                translation_key="enable_this_remote_control_on_the_pc_s_modules",
            )
        try:
            await self.client.command(action, {} if value is None else {"value": value})
        except (ConnectionError, TimeoutError, aiohttp.ClientError) as err:
            raise HomeAssistantError(
                str(err) or "Command timed out; outcome is unknown. It was not retried.",
            ) from err

    async def async_app_command(self, action: str, value=None) -> None:
        if (not self.last_update_success or not self.client.commands
                or not (self.data or {}).get("app", {}).get("control_enabled", False)):
            raise HomeAssistantError(
                "Allow Home Assistant to Manage WHAT in the PC app's Pairing and Security settings",
                translation_domain="what",
                translation_key="allow_home_assistant_to_manage_what_in_the_pc",
            )
        if action not in {"app_logging", "app_publish_interval", "app_restart"}:
            raise HomeAssistantError(
                "Unknown WHAT app command",
                translation_domain="what",
                translation_key="unknown_what_app_command",
            )
        try:
            await self.client.command(action, {} if value is None else {"value": value})
        except (ConnectionError, TimeoutError, aiohttp.ClientError) as err:
            raise HomeAssistantError(
                str(err) or "Command timed out; outcome is unknown. It was not retried.",
            ) from err

    def _wait_for_authenticated_connection(self):
        self.hello = {"name": self.entry.title, "app_version": "unknown", "device_id": self.entry.unique_id}
        self.data = {"sensors": [], "controls": {"permissions": {}, "values": {}},
                     "device_id": self.entry.unique_id}
        self.async_set_update_error(UpdateFailed("Waiting for an authenticated WHAT connection"))

    async def async_connect(self, *, restore_offline=False) -> None:
        if self.entry.options.get("direct_enabled", True) is False or self._mqtt_preferred:
            self._wait_for_authenticated_connection()
            return
        _LOGGER.debug("WHAT %s: opening paired direct connection", self.entry.unique_id)
        active = False
        try:
            self.hello, data = await self.client.connect()
            data = await self.client.activate_transport(data)
        except AuthenticationError as err:
            self.health.failed("local", err)
            raise ConfigEntryAuthFailed(
                "Update the WHAT pairing token",
                translation_domain="what",
                translation_key="update_the_what_pairing_token",
            ) from err
        except TRANSPORT_ERRORS as err:
            self.health.failed("local", err)
            if (
                not self.entry.options.get("remote_enabled", False)
                and not self.entry.options.get("mqtt_enabled", False)
                and not (restore_offline and failure_reason(err) in {"connection_error", "timeout"})
            ):
                raise ConfigEntryNotReady(
                    "Cannot reach the paired PC. It may be offline, asleep or switched off; "
                    "Home Assistant will retry automatically. If the PC is online, "
                    "check that WHAT is running and verify its address, port and pairing fingerprint.",
                    translation_domain="what",
                    translation_key="cannot_connect_to_the_paired_pc_check_app_address",
                ) from err
            # Recreate saved diagnostics while an existing PC is asleep. The
            # stream loop will retry the pinned connection before accepting data.
            self._wait_for_authenticated_connection()
        else:
            self._accept(data)
            active = True
        finally:
            # The stream loop treats an open socket as a usable route. Activation
            # can time out or be cancelled after the socket has authenticated.
            if not active:
                await self._drop_current()

    def start(self) -> None:
        self._task = self.hass.async_create_background_task(self._run(), "WHAT stream")
        self._start_route_watchers()

    def _new_client(self):
        client = WhatClient(
            async_get_clientsession(self.hass),
            **self.entry.data,
            device_id=self.entry.unique_id,
        )
        client.entity_resolver = self._entity_ids
        client.entity_capacity = self._entity_capacity
        client.desktop_factory = self._desktop_session
        return client

    def _desktop_permissions(self):
        options = self.entry.options
        return self._grant_options if options is self._route_options else options

    def _desktop_session(self, socket):
        from .desktop_bridge import DesktopBridge

        return DesktopBridge(self.hass, self.entry, socket, remote=self.transport != "local",
                             permissions=self._desktop_permissions)

    def _entity_capacity(self) -> tuple[int, int] | None:
        """Read Core's indexed count for this PC across all entity platforms."""
        from homeassistant.helpers import entity_platform, entity_registry

        # Use the same counter and threshold as Core. Omit optional feedback
        # if either API changes rather than scanning the registry on every probe.
        limit = getattr(entity_platform, "MAX_ENABLED_ENTITIES_PER_CONFIG_ENTRY", None)
        count = getattr(entity_registry.async_get(self.hass).entities,
                        "get_enabled_count_for_config_entry_id", None)
        if type(limit) is not int or limit <= 0 or not callable(count):
            return None
        enabled = count(self.entry.entry_id)
        return (enabled, limit) if type(enabled) is int and enabled >= 0 else None

    def _entity_ids(self, keys):
        """Return current registry IDs, including names changed by the user."""
        if not keys:
            return []
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        found = set()
        for key in keys:
            unique_id = f"{self.entry.unique_id}_{key}"
            for domain in ("sensor", "binary_sensor", "number", "select", "switch",
                           "button", "light", "text", "media_player", "image", "update"):
                entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
                if entity_id:
                    entity = registry.async_get(entity_id)
                    if entity and entity.config_entry_id == self.entry.entry_id:
                        found.add(entity_id)
        return sorted(found)

    async def offer_remote(self, ws):
        """Keep the offered socket alive until the stream loop releases it."""
        if (
            self._stopping
            or self._reauth_required
            or self._stream_ended
            or self._remote_offering
            or (self._remote_done is not None and (self.transport != "mqtt" or self._mqtt_requested))
            or self._remote_queue.full()
        ):
            await ws.close(code=1008, message=b"Connection already active")
            return
        self._remote_offering = True
        remote = self._new_client()
        done = asyncio.Event()
        try:
            async with asyncio.timeout(15):
                hello, data = await remote.attach(ws)
            if self._stopping or self._reauth_required or self._stream_ended:
                return
            self._remote_queue.put_nowait((remote, hello, data, done))
            await done.wait()
        except (AuthenticationError, *TRANSPORT_ERRORS) as err:
            self.health.failed("remote", err)
            raise
        finally:
            self._remote_offering = False
            await remote.close()

    @staticmethod
    def _is_open(client):
        return client.ws is not None and not getattr(client.ws, "closed", False)

    async def _activate_candidate(self, candidate, data):
        # The reverse handler can exit after offering its socket. Check both
        # sides of the activation await while the original route is still live.
        if not self._is_open(candidate):
            raise ConnectionError("Replacement closed before activation")
        if hasattr(candidate, "activate_transport"):
            data = await candidate.activate_transport(data)
            if not self._is_open(candidate):
                raise ConnectionError("Replacement closed during activation")
        return data

    async def _route_ready(self, client, route):
        if self._is_open(client):
            return True
        # No previous socket remains at this point. Mark any readings offline.
        self.health.failed(route, ConnectionError("Connection closed before the first read"))
        if self.last_update_success:
            await self._stream_update(
                self.async_set_update_error, UpdateFailed("PC disconnected; waiting for reconnect"),
            )
        return False

    async def _read_active(self):
        """Own one reader and its freshness deadline for the life of this route."""
        while True:
            data = await self.client.receive_snapshot()
            if self._route_closing:
                return
            await self._stream_update(self._accept, data)
            # MQTT may have another complete frame already queued.
            await asyncio.sleep(0)

    async def _drop_current(self):
        """Close the active client, then release its waiting remote handler."""
        # Invalidate the selection before notifying listeners or awaiting teardown.
        # Keep the last snapshot timestamp for diagnostics until the next route.
        self._route_closing = True
        self.entity_maintenance.disconnect()
        if self._reader:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        await self.client.close()
        if self._remote_done:
            self._remote_done.set()
            self._remote_done = None

    async def _finish_pending_commands(self):
        """Give existing replies a short grace period before a planned handover."""
        pending = [future for future in getattr(self.client, "pending", {}).values() if not future.done()]
        if not pending:
            return

        # Only replies are drained. Replaying an unanswered command on the next
        # route could repeat an action that the PC has already performed.
        replies = asyncio.gather(*(asyncio.shield(future) for future in pending), return_exceptions=True)
        try:
            if self._reader:
                await asyncio.wait((self._reader, replies), timeout=3, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not replies.done():
                replies.cancel()
            await asyncio.gather(replies, return_exceptions=True)
        remaining = sum(not future.done() for future in pending)
        if remaining:
            _LOGGER.debug("WHAT %s: handover grace period ended with %d command replies outstanding; not retried",
                          self.entry.unique_id, remaining)

    async def _connect_or_offer(self):
        """A slow direct connection must not hold up a prepared alternate route."""
        if self.entry.options.get("direct_enabled", True) is False or self._mqtt_preferred:
            return await self._remote_queue.get()
        candidate = self._new_client()
        connecting = asyncio.create_task(candidate.connect())
        offered = asyncio.create_task(self._remote_queue.get())
        replacement = None
        try:
            await asyncio.wait((connecting, offered), return_when=asyncio.FIRST_COMPLETED)
            if connecting.done() and isinstance(connecting.exception(), AuthenticationError):
                connecting.result()
            if not offered.done():
                offered.cancel()
                await asyncio.gather(offered, return_exceptions=True)
            if not offered.cancelled():
                replacement = offered.result()
            else:
                hello, data = connecting.result()
                replacement = (candidate, hello, data, None)
            for task in (connecting, offered):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connecting, offered, return_exceptions=True)
            if replacement[0] is not candidate:
                await candidate.close()
            return replacement
        except BaseException:
            for task in (connecting, offered):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connecting, offered, return_exceptions=True)
            if not offered.cancelled() and offered.exception() is None:
                client, _, _, finished = offered.result()
                if finished:
                    finished.set()
                await client.close()
            await candidate.close()
            raise

    def _log_connection(self, previous):
        _LOGGER.debug("WHAT %s: active route %s -> %s, app %s, %d readings",
                      self.entry.unique_id, previous, self.transport,
                      self.hello.get("app_version", "unknown"), len(self.readings))

    async def _run(self):
        delay = 1
        try:
            while True:
                # Initial publication may yield while updating a large catalogue.
                # A route closed in that interval still needs an offline update.
                if self._reader is None and self.last_update_success:
                    if not await self._route_ready(self.client, self.transport):
                        await self._drop_current()
                # Only the route adopted by this coordinator may control HA.
                if getattr(self.client, "desktop_enabled", False) is True:
                    self.client.desktop_active = True
                offered = asyncio.create_task(self._remote_queue.get())
                if self._reader is None and self.client.ws is not None:
                    self._reader = asyncio.create_task(self._read_active())
                reading = self._reader
                offer_transferred = False
                candidate = None
                candidate_done = None
                try:
                    done, _ = await asyncio.wait(
                        [offered] + ([reading] if reading else []),
                        timeout=None if reading else delay,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    # Stop the queue consumer before any socket-close await. An
                    # offer arriving during that await must stay in the queue.
                    if offered not in done:
                        offered.cancel()
                        await asyncio.gather(offered, return_exceptions=True)
                    # Even a simultaneous offer must not mask an expired stream.
                    if reading and reading in done:
                        try:
                            reading.result()
                        except TRANSPORT_ERRORS as err:
                            self.health.failed(self.transport, err)
                            _LOGGER.debug("WHAT %s: %s stream disconnected (%s)",
                                          self.entry.unique_id, self.transport,
                                          str(err) if isinstance(err, ProtocolError) else type(err).__name__)
                            await self._drop_current()
                            await self._stream_update(
                                self.async_set_update_error, UpdateFailed("PC disconnected; waiting for reconnect"),
                            )
                    if not offered.cancelled():
                        remote, hello, data, finished = offered.result()
                        route = getattr(remote, "transport", "remote" if finished else "local")
                        await self._finish_pending_commands()
                        try:
                            data = await self._activate_candidate(remote, data)
                        except TRANSPORT_ERRORS as err:
                            self.health.failed(route, err)
                            _LOGGER.debug("WHAT %s: %s replacement activation failed (%s); keeping current route",
                                          self.entry.unique_id, route, type(err).__name__)
                            continue
                        await self._drop_current()
                        if not await self._route_ready(remote, route):
                            continue
                        self.client, self.hello, self._remote_done = remote, hello, finished
                        offer_transferred = True
                        previous = self.transport
                        self.transport = route
                        await self._stream_update(self._accept, data, activated=True)
                        self._log_connection(previous)
                        delay = 1
                        continue
                    # Probe local only after idle timeout/disconnection. Never retry a command.
                    if not reading or reading not in done:
                        route = "local"
                        try:
                            candidate, hello, data, candidate_done = await self._connect_or_offer()
                            route = getattr(candidate, "transport", "remote" if candidate_done else "local")
                            data = await self._activate_candidate(candidate, data)
                        except AuthenticationError as err:
                            self.health.failed(route, err)
                            self._reauth_required = True
                            self.async_set_update_error(
                                UpdateFailed(
                                    "Pairing token rejected; update the WHAT pairing token",
                                ),
                            )
                            self.entry.async_start_reauth(self.hass)
                            return
                        except TRANSPORT_ERRORS as err:
                            self.health.failed(route, err)
                            delay = min(delay * 2, 30)
                            _LOGGER.debug("WHAT %s: %s reconnect failed (%s), retry in %ss; alternate routes remain open",
                                          self.entry.unique_id, route, type(err).__name__, delay)
                        else:
                            await self._drop_current()
                            if not await self._route_ready(candidate, route):
                                continue
                            self.client, self.hello, self._remote_done = candidate, hello, candidate_done
                            previous = self.transport
                            self.transport = route
                            await self._stream_update(self._accept, data, activated=True)
                            self._log_connection(previous)
                            delay = 1
                except Exception:
                    # A bug while handling one frame should cost a reconnect, not
                    # leave the PC offline until the integration is reloaded.
                    _LOGGER.exception("WHAT %s: error while handling the PC stream; reconnecting",
                                      self.entry.unique_id)
                    await self._drop_current()
                    await self._stream_update(self.async_set_update_error, UpdateFailed("PC stream error; reconnecting"))
                    delay = min(delay * 2, 30)
                finally:
                    if not offered.done():
                        offered.cancel()
                    await asyncio.gather(offered, return_exceptions=True)
                    # A dequeued offer is ours until installed as self.client.
                    # Cancellation during _drop_current must release it too.
                    if (
                        not offer_transferred
                        and not offered.cancelled()
                        and offered.exception() is None
                    ):
                        remote, _, _, finished = offered.result()
                        if finished:
                            finished.set()
                        await remote.close()
                    if candidate is not None and candidate is not self.client:
                        if candidate_done:
                            candidate_done.set()
                        await candidate.close()
        except Exception:
            _LOGGER.exception("WHAT stream stopped unexpectedly")
            self.async_set_update_error(
                UpdateFailed("PC stream failed; reload the WHAT integration"),
            )
        finally:
            self._stream_ended = True
            # Never leave cached readings available after the receiving task ends.
            if self.last_update_success:
                if self._stopping:
                    self.last_update_success = False
                else:
                    self.async_set_update_error(UpdateFailed("PC stream stopped"))
            await self._drop_current()
            await self._drain_offers()

    async def _probe_local(self):
        while not self._stopping:
            await asyncio.sleep(30)
            if self._stopping or self._reauth_required or (self._task is not None and self._task.done()):
                return
            if (
                self._mqtt_requested
                or not self._remote_done
                or self._remote_queue.full()
            ):
                continue
            candidate = self._new_client()
            try:
                hello, data = await candidate.connect()
                if (
                    self._stopping
                    or self._stream_ended
                    or self._reauth_required
                    or self._remote_queue.full()
                ):
                    await candidate.close()
                else:
                    self._remote_queue.put_nowait((candidate, hello, data, None))
            except asyncio.CancelledError:
                await candidate.close()
                raise
            except AuthenticationError as err:
                self.health.failed("local", err)
                await candidate.close()
                # Preserve a working remote stream. Once it disconnects, the
                # main reconnect loop will request reauth if rejection persists.
                return
            except TRANSPORT_ERRORS as err:
                self.health.failed("local", err)
                await candidate.close()

    async def async_stop(self):
        """Stop route producers before closing clients and draining queued offers."""
        _LOGGER.debug("WHAT %s: stopping transport tasks", self.entry.unique_id)
        self._stopping = True
        self.entity_maintenance.stop()
        if self._mqtt_task:
            self._mqtt_task.cancel()
            await asyncio.gather(self._mqtt_task, return_exceptions=True)
            self._mqtt_task = None
        if self._probe_task:
            self._probe_task.cancel()
            await asyncio.gather(self._probe_task, return_exceptions=True)
            self._probe_task = None
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._drop_current()
        await self._drain_offers()
        self.entity_maintenance.stop()

    async def _drain_offers(self):
        while not self._remote_queue.empty():
            client, _, _, done = self._remote_queue.get_nowait()
            if done:
                done.set()
            await client.close()
