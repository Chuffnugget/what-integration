"""A per-route Desktop session with scoped subscriptions and actions."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import json
import logging
import re

from homeassistant.core import Context, SupportsResponse, callback
from homeassistant.components.device_automation import action as device_action
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.service import async_get_all_descriptions
from yarl import URL

from .desktop_catalog import ADVANCED, CONTROL, CONTROL_ALL_LIGHTS, PRESETS, DesktopCatalog, SearchChanged, access_mode, current_id, entity_attributes, view_all
from .desktop_controls import DesktopError, validate_fields
from .desktop_details import SnapshotUnavailable, detail, group_members
from .desktop_video import CameraPush
from . import desktop_dashboards, desktop_templates

_LOGGER = logging.getLogger(__name__)
REQUEST_ID = re.compile(r"[a-f0-9]{32}")
MAX_CAMERAS = 2


class DesktopBridge:
    """One authenticated, selected route. No state or pending work crosses PCs."""

    def __init__(self, hass, entry, ws, *, remote=False, permissions=None):
        self.hass, self.ws = hass, ws
        self.remote = remote
        self.catalog = DesktopCatalog(hass, entry, permissions=permissions)
        self.tasks = set()
        self.cancelable = {}
        # A tile can be replaced as soon as it is cancelled. Hold its provider
        # slot until the reader has actually exited, even during slow RTSP close.
        self.cameras: dict[str, CameraPush] = {}
        self.camera_slots = asyncio.BoundedSemaphore(MAX_CAMERAS)
        self.bindings = []
        self.watched_bindings = {}
        self.local_entities = set()
        self.registry_only_ids = set()
        self.unlisten = None
        self.registry_unlisten = None
        self.timer = None
        self.subscription_id = ""
        self.subscription_revision = None
        self.latest_subscription = ""
        self.subscription_task = None
        self.queued_subscription = None
        self.initial_snapshot = ""
        self.next_flush = 0
        self.dirty = set()
        self.reindex = False
        self.refreshing = False
        self.action_ids = set()
        self.recent = deque()
        self.closed = False
        self.send_lock = asyncio.Lock()
        self._dashboard_lock = asyncio.Lock()
        self._script_options = None
        self._script_listeners = []
        self._script_revision = 0
        self._script_lock = asyncio.Lock()

    async def start(self):
        async with self._writer() as send:
            if not self.closed:
                await send(self._ready_message())

    def _ready_message(self):
        ready = {"type": "desktop_ready", "widget_templates": True}
        if not self.remote:
            ready["camera_stream"] = True
        try:
            options = self.catalog.permissions
            if desktop_dashboards.allowed(options):
                ready["dashboard_import"] = True
            mode = access_mode(options)
            if (view_all(options) or self.catalog.grants()[0]
                    or (mode == "selected" and options.get(CONTROL_ALL_LIGHTS) is True)
                    or (mode != "view" and options.get(ADVANCED) is True and options.get(PRESETS))):
                url = URL(get_url(self.hass, prefer_external=self.remote))
                if url.scheme in ("https", "http") and url.host and not url.user and not url.password:
                    ready["web_url"] = str(url.origin())
        except (NoURLAvailableError, ValueError):
            pass
        return ready

    async def close(self):
        self.closed = True
        self.queued_subscription = None
        self._clear_subscription()
        for unsubscribe in self._script_listeners:
            unsubscribe()
        self._script_listeners.clear()
        tasks = list(self.tasks)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # gather() can return for an already-finished reader before the
        # event loop runs its completion callback.
        self.cameras.clear()
        self.cancelable.clear()
        self.tasks.clear()

    def _track(self, coro):
        task = self.hass.async_create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _check_row(self, row):
        # Registry and helper changes need not replace the pairing's options.
        # Retain snapshot ordering, but never deliver a row that lost its grant.
        if not row.get("domain") or row["domain"] == "action":
            return row
        try:
            # An entity-name grant can predate the registry entry. Resolve by the
            # original name, then reject both a rename and a replacement.
            entity_id, entry = self.catalog.resolve({"entity_id": row["entity_id"]})
            state = self.hass.states.get(entity_id)
            identity_ok = entity_id == row["entity_id"] and (entry.id if entry else "") == row["registry_id"]
            masked = (row["domain"] in ("text", "input_text") and state is not None
                      and entity_attributes(row["domain"], state.attributes, entry).get("mode") == "password")
            if identity_ok and not masked and (state is not None or not row.get("available")):
                if state is None and row.get("state_present") is not False:
                    row = {**row, "state_present": False}
                if "artwork" in row and self.catalog.shared_cover(state, entry) != row["artwork"]:
                    return {key: value for key, value in row.items() if key != "artwork"}
                return row
        except DesktopError:
            pass
        return {"entity_id": row["entity_id"], "registry_id": row["registry_id"],
                "state": "unavailable", "available": False, "actions": [], "attributes": {}}

    def _retry_search(self, identifier):
        # The picker retries busy responses at the same offset. An empty
        # success would look like the end of a still-populated list.
        self.catalog.discard_search_order()
        return {"type": "desktop_result", "id": identifier, "ok": False,
                "code": "busy", "message": "Entities changed. Try loading this list again."}

    def _check_search(self, message, sources):
        # A menu can include entities outside the current page. Check only
        # identities supporting returned rows and visible menu choices.
        identities = {(r["entity_id"], r["registry_id"]) for r in message["rows"]}
        identities.update(sources[("domain", d)] for d in message["domains"])
        identities.update(sources[("area", a["id"])] for a in message["areas"])
        current = {}
        for entity_id, registry_id in identities:
            if message.get("device_filter") and not self.catalog.belongs_to_device(entity_id, message["device_filter"]):
                continue
            try:
                row = self.catalog.row({"entity_id": entity_id}, metadata_only=True)
            except DesktopError:
                continue
            if row["entity_id"] == entity_id and row["registry_id"] == registry_id:
                current[entity_id, registry_id] = row

        # A subscription needs its original binding to clear a revoked value.
        # Search may drop a stale result entirely, including its identifiers.
        checked = []
        for row in message["rows"]:
            metadata = current.get((row["entity_id"], row["registry_id"]))
            if metadata and all(row[key] == metadata[key] for key in ("name", "device", "area_id", "area")):
                checked.append(self._check_row(row))
        domains = {r["domain"] for r in current.values()}
        areas = {(r["area_id"], r["area"][:128]) for r in current.values() if r["area_id"]}
        message["domains"] = [d for d in message["domains"] if d in domains]
        message["areas"] = [a for a in message["areas"] if (a["id"], a["name"]) in areas]
        message["shared_total"] = max(0, message["shared_total"] - (len(identities) - len(current)))
        dropped = len(message["rows"]) - len(checked)
        message["total"] = max(0, min(message["shared_total"], message["total"] - dropped))
        message["rows"] = checked

    @asynccontextmanager
    async def _writer(self):
        """Take the final delivery slot before reading grants, identities or templates."""
        async with self.send_lock:
            if getattr(type(self.ws), "ordered_writer", None) is None:
                yield self.ws.send_json
            else:
                async with self.ws.ordered_writer() as send:
                    yield send

    async def _send(self, message, *, revision=None, detail_source=None, menu_sources=None,
                    scroll_offset=None, dashboard=None):
        async with self._writer() as send:
            if self.closed:
                return
            if message["type"] == "desktop_states" and self.subscription_id != message.get("id"):
                return
            if revision is not None and self.catalog.permissions is not revision:
                if message["type"] != "desktop_result":
                    return
                message = {"type": "desktop_result", "id": message["id"], "ok": False,
                           "message": "Sharing changed. Request the current selection again."}
            elif dashboard is not None and message.get("ok") and (
                    not desktop_dashboards.allowed(self.catalog.permissions) or not dashboard.current(self.hass)):
                message = {"type": "desktop_result", "id": message["id"], "ok": False,
                           "message": "Dashboard sharing changed. Refresh the dashboard list."}
            elif detail_source is not None and message.get("ok"):
                # A disabled source, changed image or new group membership can
                # supersede the result while it waits for the socket.
                binding, kind, entity_id, image_state, named_target = detail_source
                try:
                    if self._detail_entity(binding, kind, named_target) != entity_id:
                        raise DesktopError("The entity is unavailable.")
                    if kind == "image" and self.hass.states.get(entity_id) is not image_state:
                        raise DesktopError("The picture changed. Request the current image again.")
                    if kind == "group":
                        message["data"] = group_members(self.catalog, binding)
                except DesktopError as err:
                    message = {"type": "desktop_result", "id": message["id"], "ok": False, "message": str(err)}
            if any("template_id" in row for row in message.get("rows", ())):
                if self.subscription_id != message.get("id"):
                    return
                # Render once with the current grants, after acquiring the socket.
                # An unlocked asyncio.Lock may already have a waiter ahead of us.
                sources = {desktop_templates.template_key(b["template"]): b["template"]
                           for b in self.bindings if "template" in b}
                for row in message["rows"]:
                    if "template_id" not in row or "available" in row:
                        continue  # Keep planning errors, including the watch limit.
                    source = sources.get(row["template_id"])
                    if source is None:
                        row.update(available=False, message="The template is no longer selected.")
                        continue
                    try:
                        row.update(available=True, state=desktop_templates.render(self.catalog, source))
                    except DesktopError as err:
                        row.update(available=False, message=str(err))
            if menu_sources and message.get("ok"):
                count = len(message["rows"])
                choices = len(message["domains"]) + len(message["areas"])
                self._check_search(message, menu_sources)
                if scroll_offset is not None and (
                        len(message["rows"]) != count or (not count and scroll_offset < message["total"])
                        or len(message["domains"]) + len(message["areas"]) != choices):
                    message = self._retry_search(message["id"])
            elif message.get("rows"):
                message["rows"] = [self._check_row(row) for row in message["rows"]]
            await send(message)
            return message.get("ok")

    def _named_target(self, msg):
        # Imported YAML may specify only an entity name. A new device can
        # acquire that name while a request waits. Keep the original grant
        # lookup by name, including legacy selections that predate registration.
        binding = msg.get("binding")
        if msg.get("op") not in ("action", "detail", "camera_open") or not isinstance(binding, dict) or binding.get("registry_id"):
            return None
        name = binding.get("entity_id")
        if not isinstance(name, str) or not 1 <= len(name) <= 256 or self.catalog.preset(name):
            return None
        item = er.async_get(self.hass).async_get(name)
        return item.id if item else ""

    async def submit(self, msg):
        identifier = msg.get("id")
        if self.closed or not isinstance(identifier, str) or not REQUEST_ID.fullmatch(identifier):
            return
        op = msg.get("op")
        if op == "camera_ack":
            # No reply or task allocation. Credits cannot start a camera or
            # consume the request budget needed for controls and navigation.
            target = msg.get("target")
            if isinstance(target, str) and (camera := self.cameras.get(target)):
                camera.ack(msg.get("seq"))
            return
        now = self.hass.loop.time()
        while self.recent and self.recent[0] <= now - 1:
            self.recent.popleft()
        if identifier in self.cancelable:
            return
        if op == "cancel":
            await self._process(identifier, msg)
            return
        if len(self.recent) >= 40 or (op != "subscribe" and len(self.tasks) >= 12):
            # Reply on the reader rather than spawning unbounded tasks behind a
            # slow socket. No service call has started for this request.
            message = ("Home Assistant is busy. The action was not run. Try again."
                       if op == "action" else "Home Assistant is busy. Try again.")
            await self._send({"type": "desktop_result", "id": identifier, "ok": False, "code": "busy", "message": message})
            return
        self.recent.append(now)
        if op == "camera_open":
            if self.remote or len(self.cameras) >= MAX_CAMERAS:
                await self._send({"type": "desktop_result", "id": identifier, "ok": False,
                                  "code": "stream_unavailable", "message": "Live video is unavailable on this connection."})
                return
            camera = CameraPush(self, msg, self._named_target(msg))
            self.cameras[identifier] = camera
            task = self.hass.async_create_background_task(camera.run(), "WHAT Desktop camera")
            self.tasks.add(task)
            self.cancelable[identifier] = task

            def finished(done):
                self.tasks.discard(done)
                self.cancelable.pop(identifier, None)
                self.cameras.pop(identifier, None)

            task.add_done_callback(finished)
            return
        if op == "subscribe":
            self.latest_subscription = identifier
            # Keep the newest desired watch set even when all ordinary reads are busy.
            # A replacement can sit behind a slow snapshot. Keep the grant
            # under which it arrived even if a different one is active later.
            self.queued_subscription = (identifier, msg, self.catalog.permissions)
            if self.subscription_task is None or self.subscription_task.done():
                self.subscription_task = self._track(self._apply_subscriptions())
            return
        # Capture the grant before scheduling. Re-enabling a PC must never
        # authorize a command queued under a previous grant.
        task = self._track(self._process(identifier, msg, revision=self.catalog.permissions,
                                         named_target=self._named_target(msg)))
        if op in ("search", "detail", "dashboard_list", "dashboard_get"):
            self.cancelable[identifier] = task
            task.add_done_callback(lambda done: self.cancelable.pop(identifier, None))

    async def _apply_subscriptions(self):
        try:
            while self.queued_subscription is not None and not self.closed:
                identifier, msg, revision = self.queued_subscription
                self.queued_subscription = None
                await self._process(identifier, msg, revision=revision)
        finally:
            self.subscription_task = None

    async def _process(self, identifier, msg, *, revision=None, named_target=None):
        reply = {"type": "desktop_result", "id": identifier}
        extra_rows = []
        detail_source = None
        menu_sources = None
        dashboard = None
        if revision is None:
            revision = self.catalog.permissions
            named_target = self._named_target(msg)
        try:
            async with asyncio.timeout(15):
                op = msg.get("op")
                # This optional value only rejects a mismatch. Never resolve
                # a name through it or treat it as a permission.
                if named_target is not None and msg.get("expected_registry_id", named_target) != named_target:
                    raise DesktopError("The target changed. Check the entity before trying again.")
                if op in ("search", "subscribe", "action"):
                    await self._refresh_scripts(revision)
                if op == "search":
                    menu_sources = {}
                    filters = {}
                    if "device_id" in msg:
                        filters["device_id"] = msg["device_id"]
                    if msg.get("continuous") is True:
                        filters["continuous"] = True
                    data = await self.catalog.search(msg.get("query", ""), msg.get("kind", ""),
                                                     msg.get("offset", 0), msg.get("limit", 25),
                                                     msg.get("area", ""), msg.get("domain", ""), menu_sources,
                                                     **filters)
                    # Keep at least the first matching row when sizing the browse menus.
                    first_size = len(json.dumps(data["rows"][0])) + 2 if data["rows"] else 0
                    row_budget = 480_000
                    for choices in (data["domains"], data["areas"]):
                        for index, choice in enumerate(choices):
                            size = len(json.dumps(choice)) + 2
                            if row_budget - size < first_size:
                                del choices[index:]
                                break
                            row_budget -= size
                    data["rows"] = next(self._chunks(data["rows"], budget=row_budget, search=True), [])
                elif op in ("dashboard_list", "dashboard_get"):
                    async with self._dashboard_lock:
                        if self.catalog.permissions is not revision or not desktop_dashboards.allowed(revision):
                            raise DesktopError("Enable View all entities and Allow dashboard imports for this PC in Home Assistant.")
                        dashboard = await desktop_dashboards.prepare(self.hass, msg)
                        data = {"data": dashboard.parts[0]}
                elif op == "cancel":
                    target = msg.get("target")
                    task = self.cancelable.get(target) if isinstance(target, str) else None
                    if task:
                        self.cameras.pop(target, None)
                        if not task.cancelling():
                            task.cancel()
                    data = {}
                elif op == "subscribe":
                    if self.catalog.permissions is not revision:
                        raise DesktopError("Sharing changed. Request the current selection again.")
                    if self.latest_subscription and self.latest_subscription != identifier:
                        raise DesktopError("The subscription was superseded.")
                    chunks = self._subscribe(identifier, msg.get("bindings"))
                    extra_rows = chunks[1:]
                    remaining_rows = sum(len(chunk) for chunk in extra_rows)
                    data = {"rows": chunks[0] if chunks else [], "snapshot_complete": not extra_rows}
                elif op == "action":
                    if identifier in self.action_ids or len(self.action_ids) >= 65536:
                        raise DesktopError("Action already submitted or session limit reached.")
                    self.action_ids.add(identifier)
                    data = await self._action(msg, revision, named_target)
                elif op == "detail":
                    kind = msg.get("kind")
                    entity_id = self._detail_entity(msg.get("binding"), kind, named_target)
                    image_state = self.hass.states.get(entity_id) if kind == "image" else None
                    detail_source = (msg["binding"], kind, entity_id, image_state, named_target)
                    if kind == "group":
                        data = {}
                    elif kind == "history":
                        keys = ("hours", "sample_limit", "attribute", "period", "stat_types",
                                "buckets", "aggregate_func", "state_map")
                        options = {key: msg[key] for key in keys if key in msg}
                        data = {"data": await detail(self.hass, entity_id, kind, False, options)}
                    else:
                        data = {"data": await detail(self.hass, entity_id, kind, msg.get("prefer_stream") is True)}
                else:
                    raise DesktopError("Unsupported Desktop operation.")
                reply.update(ok=True, **data)
                if len(json.dumps(reply).encode()) > 500_000:
                    raise DesktopError("This selection is too large. Choose fewer entities.")
        except SearchChanged:
            reply = self._retry_search(identifier)
        except DesktopError as err:
            reply = {"type": "desktop_result", "id": identifier, "ok": False, "message": str(err)[:256]}
            if isinstance(err, SnapshotUnavailable):
                reply["code"] = "snapshot_unavailable"
        except TimeoutError:
            message = ("Home Assistant could not confirm the action. Check the target before trying again."
                       if msg.get("op") == "action" else "Home Assistant did not respond in time.")
            reply = {"type": "desktop_result", "id": identifier, "ok": False, "message": message}
            if msg.get("op") == "detail":
                reply["code"] = "timeout"
        except Exception as err:
            # Some provider exceptions contain user data or camera credentials.
            _LOGGER.debug("WHAT Desktop request failed (%s)", type(err).__name__)
            reply = {"type": "desktop_result", "id": identifier, "ok": False,
                     "message": "Home Assistant could not complete the request. Check the entity and action settings."}
        try:
            scroll_offset = msg.get("offset", 0) if msg.get("continuous") is True else None
            sent = await self._send(reply, revision=revision, detail_source=detail_source, menu_sources=menu_sources,
                                    scroll_offset=scroll_offset, dashboard=dashboard)
            if dashboard is not None:
                for part in dashboard.parts[1:]:
                    if not sent:
                        break
                    await asyncio.sleep(0)  # Let the route reader cancel between frames.
                    sent = await self._send({**reply, "data": part}, revision=revision, dashboard=dashboard)
            for chunk in extra_rows:
                if not sent or self.subscription_id != identifier:
                    break
                remaining_rows -= len(chunk)
                await self._send({"type": "desktop_states", "id": identifier, "rows": chunk,
                                  "snapshot_complete": remaining_rows == 0}, revision=revision)
        except Exception as err:
            _LOGGER.debug("WHAT Desktop reply could not be delivered (%s)", type(err).__name__)
        finally:
            if msg.get("op") == "subscribe" and self.initial_snapshot == identifier:
                if self.catalog.permissions is not revision:
                    self._clear_subscription()
                else:
                    self.initial_snapshot = ""
                    if self.dirty or self.reindex:
                        self._schedule()

    @callback
    def _script_changed(self, event):
        if event.data.get("domain") == "script" and not self.closed:
            self._script_revision += 1
            self._script_options = None
            # Service definitions can change without an entity state event.
            # Refresh all subscribed scripts together on the normal flush timer.
            self.dirty.update(key for key in self.watched_bindings if key.startswith("script."))
            if self.dirty:
                self._schedule()

    async def _refresh_scripts(self, revision):
        if self._script_options is revision:
            return
        async with self._script_lock:
            while self._script_options is not revision:
                if self.closed or self.catalog.permissions is not revision:
                    raise DesktopError("Sharing changed. Request the current selection again.")
                version = self._script_revision
                mode = access_mode(revision)
                descriptions = {}
                if mode == "control" or (mode == "selected" and
                        any(current_id(self.hass, key).startswith("script.") for key in revision.get(CONTROL, ()))):
                    if not self._script_listeners:
                        self._script_listeners = [self.hass.bus.async_listen(event, self._script_changed)
                                                  for event in ("service_registered", "service_removed")]
                    if self.hass.services.has_service("script", "turn_on"):
                        descriptions = await async_get_all_descriptions(self.hass)
                if version == self._script_revision and self.catalog.permissions is revision and not self.closed:
                    self.catalog.descriptions = descriptions
                    self._script_options = revision

    async def _action(self, msg, revision, named_target):
        if self.closed or self.catalog.permissions is not revision:
            raise DesktopError("Sharing changed. Review the action before trying again.")
        binding = msg.get("binding")
        row = self.catalog.row(binding)
        if named_target is not None and row["registry_id"] != named_target:
            raise DesktopError("The target changed. Check the entity before trying again.")
        if not row["available"]:
            raise DesktopError("The entity or action is unavailable.")
        requested, data = msg.get("action"), msg.get("data", {})
        spec = next((action for action in row["actions"] if action["id"] == requested), None)
        if not spec:
            raise DesktopError("This PC has no access to this action.")
        if "templates" in msg:
            data = desktop_templates.action_values(self.catalog, spec["fields"], data, msg["templates"])
        validate_fields(spec["fields"], data)
        if row["domain"] == "action":
            preset = self.catalog.preset(row["entity_id"])
            if configured := preset.get("device_action"):
                config = await device_action.async_validate_action_config(self.hass, configured)
                if (self.closed or self.catalog.permissions is not revision
                        or self.catalog.preset(row["entity_id"]) != preset):
                    raise DesktopError("The saved action changed.")
                await device_action.async_call_action_from_config(self.hass, config, {}, Context())
                return {"message": "Device action accepted by Home Assistant."}
            domain, service = preset["service"].split(".", 1)
            target, data = preset.get("target") or None, preset.get("data", {})
        else:
            entity_id, _ = self.catalog.resolve(binding, write=True)
            target = {"entity_id": entity_id}
            domain, service = requested.split(".", 1)
            if requested in ("light.set_effect", "remote.select_activity"):
                service = "turn_on"
            if requested == "light.turn_on" and "rgb_color" in data and "color_temp_kelvin" in data:
                raise DesktopError("Choose either a colour or a colour temperature.")
            if requested == "climate.set_temperature_range":
                if data["target_temp_low"] > data["target_temp_high"]:
                    raise DesktopError("The low temperature must be at or below the high temperature.")
                service = "set_temperature"
            if domain == "script" and service == entity_id.split(".", 1)[1]:
                service, data = "turn_on", {"variables": data}
            if requested == "automation.trigger":
                data = {"skip_condition": False}
        await self.hass.services.async_call(domain, service, data, target=target, blocking=True,
            return_response=self.hass.services.supports_response(domain, service) == SupportsResponse.ONLY)
        return {"message": "Action accepted by Home Assistant."}

    def _clear_subscription(self):
        for name in ("unlisten", "registry_unlisten", "timer"):
            cancel = getattr(self, name)
            if cancel:
                cancel.cancel() if name == "timer" else cancel()
                setattr(self, name, None)
        self.bindings = []
        self.watched_bindings.clear()
        self.local_entities.clear()
        self.registry_only_ids.clear()
        self.subscription_id = ""
        self.subscription_revision = None
        self.initial_snapshot = ""
        self.next_flush = 0
        self.dirty.clear()
        self.reindex = False

    def _detail_entity(self, binding, kind, named_target):
        # Re-read the live grant before the lookup and immediately before delivery.
        entity_id, _ = self.catalog.resolve(binding)
        row = self.catalog.row(binding)
        if named_target is not None and row["registry_id"] != named_target:
            raise DesktopError("The target changed. Request the details again.")
        if not row["available"] and not (
            kind == "history" and row["domain"] in {"sensor", "number", "input_number", "counter"}
        ):
            raise DesktopError("The entity is unavailable.")
        return entity_id

    def _safe_row(self, binding):
        if "template" in binding:
            # Only queue the key. The text may become private before delivery.
            return {"template_id": desktop_templates.template_key(binding["template"])}
        try:
            row = self.catalog.row(binding, include_capabilities=True)
            if binding.get("prefer_local") and row.get("local_reading_id"):
                row.pop("state", None)
            return row
        except ValueError:
            # Echo only the identity of the failed watch. A deleted registry
            # entry's old name may now resolve to another watched entity.
            key = "registry_id" if binding.get("registry_id") else "entity_id"
            identity = {key: binding[key]} if key in binding else {}
            return {**identity, "state": "unavailable", "available": False, "actions": [], "attributes": {}}

    def _subscribe(self, identifier, bindings):
        if not isinstance(bindings, list) or len(bindings) > 128:
            raise DesktopError("Select at most 128 entities per installation.")
        cleaned = []
        for binding in bindings:
            if isinstance(binding, dict) and "template" in binding:
                source = binding["template"]
                if set(binding) != {"template"} or not isinstance(source, str) or len(source) > 1024:
                    raise DesktopError("Use a widget template of at most 1024 characters.")
                cleaned.append({"template": source})
                continue
            if not isinstance(binding, dict) or not all(isinstance(v, str) and len(v) <= 256 for v in
                    (binding.get("entity_id", ""), binding.get("registry_id", ""))):
                raise DesktopError("Invalid entity binding.")
            cleaned.append({k: binding[k] for k in ("entity_id", "registry_id") if binding.get(k)})
            if binding.get("prefer_local") is True:
                cleaned[-1]["prefer_local"] = True
        # Plan listeners from the full rows before reducing oversized wire rows.
        # This keeps the affected widgets subscribed so they can recover.
        rows, plan = self._plan_watch(cleaned)
        chunks = list(self._chunks(rows))
        self._clear_subscription()
        self.subscription_id = identifier
        self.subscription_revision = self.catalog.permissions
        # A delta that overtakes a later snapshot chunk could restore an old value.
        self.initial_snapshot = identifier
        self.bindings = cleaned
        self._listen(*plan)
        if cleaned:
            self.registry_unlisten = self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        return chunks

    def _watch(self):
        rows, plan = self._plan_watch(self.bindings)
        self._listen(*plan)
        return rows

    def _listen(self, watched, registry_only, local):
        if self.unlisten:
            self.unlisten()
            self.unlisten = None
        self.watched_bindings = watched
        self.registry_only_ids = registry_only
        self.local_entities = local
        if watched:
            self.unlisten = async_track_state_change_event(self.hass, watched, self._changed)

    def _plan_watch(self, bindings):
        rows = []
        # Only listen to entities actually shared with this PC.
        watched, registry_only, local = {}, set(), set()
        ordinary = {}
        for binding in bindings:
            if "template" not in binding:
                row = self._safe_row(binding)
                ordinary[id(binding)] = row
                if row.get("domain") == "action":
                    continue
                entity_id = row.get("entity_id")
                if row.get("local_reading_id") and binding.get("prefer_local"):
                    local.add(entity_id)
                    continue
                if "domain" not in row:
                    # Keep the ordinary unavailable response, but listen for a saved
                    # state-only entity's first reading if this PC may view it.
                    try:
                        entity_id, item = self.catalog.resolve(binding, include_disabled=True, allow_missing_state=True)
                    except DesktopError:
                        continue
                    if item and item.disabled_by is not None:
                        # A registry ID can resolve to a new name after a rename.
                        # Track that name for re-enable events without reading its state.
                        registry_only.add(entity_id)
                        continue
                watched.setdefault(entity_id, []).append(binding)
        for binding in bindings:
            if "template" not in binding:
                rows.append(ordinary[id(binding)])
                continue
            try:
                deps = desktop_templates.dependencies(binding["template"])
                if len(watched.keys() | set(deps)) > 128:
                    raise DesktopError("Widget templates and readings can watch up to 128 entities per home.")
                if not view_all(self.catalog.permissions):
                    items = [self.catalog.resolve({"entity_id": entity_id}, include_disabled=True, allow_missing_state=True)[1]
                             for entity_id in deps]
                    if any(item and item.disabled_by is not None for item in items):
                        # Re-check when a shared entity is enabled. Start state listeners only
                        # once every dependency is usable and has passed the PC's grant check.
                        registry_only.update(deps)
                        raise DesktopError("This entity is unavailable.")
                for entity_id in deps:
                    watched.setdefault(entity_id, []).append(binding)
                row = self._safe_row(binding)
            except DesktopError as err:
                row = {"template_id": desktop_templates.template_key(binding["template"]),
                       "available": False, "message": str(err)}
            rows.append(row)
        return rows, (watched, registry_only, local)

    @callback
    def _changed(self, event):
        self.dirty.add(event.data["entity_id"])
        self._schedule()

    @callback
    def _registry_changed(self, event):
        ids = {event.data.get("entity_id"), event.data.get("old_entity_id")} - {None}
        if (self.watched_bindings.keys() & ids or self.local_entities & ids or self.registry_only_ids & ids
                or any(b.get("entity_id") in ids for b in self.bindings)):
            self.reindex = True
            self._schedule()

    @staticmethod
    def _chunks(rows, *, budget=480_000, search=False):
        chunk, size = [], 0
        for row in rows:
            row_size = len(json.dumps(row).encode()) + 2
            if row_size > budget and row.get("domain") in ("input_select", "select"):
                # The action carries the complete option list. Avoid sending a
                # redundant, truncated attribute copy on very large selectors.
                controls = row.get("actions") or row.get("capabilities", ())
                if any(f.get("options") for control in controls for f in control["fields"]):
                    row = row | {"attributes": {k: v for k, v in row["attributes"].items() if k != "options"}}
                    row_size = len(json.dumps(row).encode()) + 2
            if row_size > budget:
                message = f"Too much data for {row.get('entity_id', 'this widget')}. Reduce its options."
                if search:
                    raise DesktopError(message)
                # Use the same per-widget failure for snapshots and live changes.
                row = {k: v for k, v in row.items() if k in ("entity_id", "registry_id", "template_id")}
                row.update(available=False, state="unavailable", actions=[], attributes={}, message=message)
                row_size = len(json.dumps(row).encode()) + 2
            if "template_id" in row:
                # Reserve space for up to 1024 escaped characters at delivery.
                row_size = max(row_size, 13_000)
            if chunk and size + row_size > budget:
                yield chunk
                chunk, size = [], 0
            chunk.append(row)
            size += row_size
        if chunk:
            yield chunk

    def _schedule(self):
        if self.timer is None and not self.refreshing and not self.initial_snapshot and not self.closed:
            # The first update after idle goes out immediately. A burst still
            # coalesces to the latest values at most ten times per second.
            self.timer = self.hass.loop.call_at(max(self.hass.loop.time(), self.next_flush), self._flush_later)

    @callback
    def _flush_later(self):
        self.timer = None
        self.refreshing = True
        self.next_flush = self.hass.loop.time() + 0.1
        self._track(self._flush(self.subscription_id))

    async def _flush(self, identifier):
        try:
            if identifier != self.subscription_id:
                return
            revision = self.catalog.permissions
            if revision is not self.subscription_revision:
                # Config entry reload is asynchronous. An old watch must not
                # start streaming under permissions granted in the meantime.
                self._clear_subscription()
                return
            changed, self.dirty = self.dirty, set()
            if self.reindex or any(key.startswith("script.") for key in changed):
                async with asyncio.timeout(15):
                    await self._refresh_scripts(revision)
                if identifier != self.subscription_id or self.closed:
                    return
            if self.reindex:
                self.reindex = False
                rows = self._watch()
            else:
                affected = {id(binding): binding for entity_id in changed
                            for binding in self.watched_bindings.get(entity_id, ())}
                rows = [self._safe_row(binding) for binding in affected.values()]
            # Keep large multi-widget subscriptions below the transport envelope.
            for chunk in self._chunks(rows):
                if identifier != self.subscription_id or self.closed:
                    return
                await self._send({"type": "desktop_states", "id": identifier, "rows": chunk},
                                 revision=revision)
        except Exception as err:
            _LOGGER.debug("WHAT Desktop state updates stopped (%s)", type(err).__name__)
        finally:
            self.refreshing = False
            if self.dirty or self.reindex:
                self._schedule()

