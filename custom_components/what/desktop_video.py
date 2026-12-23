"""Push bounded video frames over the existing, authenticated local Desktop socket."""
from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing
import logging

from . import desktop_camera
from .desktop_controls import DesktopError

_LOGGER = logging.getLogger(__name__)
STALL_TIMEOUT = 12
HANDOFF_TIMEOUT = 6


class CameraPush:
    """One source and a two-frame window. Only the originating route can grant credits."""

    def __init__(self, bridge, message, named_target):
        self.bridge = bridge
        self.revision = bridge.catalog.permissions
        self.identifier = message["id"]
        self.binding = message.get("binding")
        self.fps = message.get("fps")
        self.named_target = named_target
        self.expected = message.get("expected_registry_id", named_target)
        self._pending: set[int] = set()
        self._writable = asyncio.Event()
        self._writable.set()

    def ack(self, sequence):
        if type(sequence) is int and sequence in self._pending:
            self._pending.remove(sequence)
            self._writable.set()

    def _target(self):
        bridge = self.bridge
        if (bridge.closed or bridge.remote or bridge.cameras.get(self.identifier) is not self
                or bridge.catalog.permissions is not self.revision
                or (self.named_target is not None and self.expected != self.named_target)):
            raise DesktopError("Camera access changed.")
        entity_id = bridge._detail_entity(self.binding, "camera", self.named_target)
        if not entity_id.startswith("camera."):
            raise DesktopError("Choose a shared camera.")
        return entity_id

    async def _pump(self):
        if type(self.fps) is not int or self.fps not in (5, 10, 15, 24, 30):
            raise ValueError("Invalid frame rate")
        bridge = self.bridge
        entity_id = self._target()
        sequence = 0
        async with aclosing(desktop_camera.camera_frames(bridge.hass, entity_id, self.fps)) as source:
            while not bridge.closed:
                # A lost client must release its provider even without an explicit cancel.
                async with asyncio.timeout(STALL_TIMEOUT):
                    await self._writable.wait()
                    # An ACK can arrive long after the previous send. Stop a
                    # revoked or replaced source before asking for more data.
                    if sequence and self._target() != entity_id:
                        raise DesktopError("Camera changed.")
                    jpeg = await anext(source)
                    if (not 5 <= len(jpeg) <= 220_000 or not jpeg.startswith(b"\xff\xd8\xff")
                            or not jpeg.endswith(b"\xff\xd9")):
                        raise ValueError("Invalid camera frame")
                    image = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
                    async with bridge.send_lock:
                        # Recheck the exact selection after capture and after
                        # waiting for the wire, even when binding only by name.
                        if self._target() != entity_id:
                            raise DesktopError("Camera changed.")
                        sequence += 1
                        self._pending.add(sequence)
                        if len(self._pending) == 2:
                            self._writable.clear()
                        await bridge.ws.send_json({"type": "desktop_camera", "id": self.identifier,
                                                   "seq": sequence, "image": image})

    async def run(self):
        code = "stream_unavailable"
        reason = "Live video is unavailable. Trying snapshots."
        # Wait in the cancellable camera task, never on the socket reader.
        # _pump checks the captured grant and entity again once admitted.
        try:
            async with asyncio.timeout(HANDOFF_TIMEOUT):
                await self.bridge.camera_slots.acquire()
        except TimeoutError:
            code = "busy"
            reason = "A previous camera is still closing. Try again shortly."
        else:
            try:
                await self._pump()
            except desktop_camera.CameraStreamUnavailable:
                pass
            except DesktopError:
                code = "forbidden"
                reason = "Camera unavailable or no longer shared."
            except Exception as err:
                # Provider errors may contain the camera address and credentials.
                _LOGGER.debug("WHAT Desktop camera ended (%s)", type(err).__name__)
            finally:
                self.bridge.camera_slots.release()
        if not self.bridge.closed and self.bridge.cameras.get(self.identifier) is self:
            # The client can replace this failed request immediately after
            # receiving the reply, before the task's done callback runs.
            self.bridge.cameras.pop(self.identifier)
            try:
                async with asyncio.timeout(3):
                    await self.bridge._send({"type": "desktop_result", "id": self.identifier,
                                             "ok": False, "code": code, "message": reason})
            except Exception as err:
                _LOGGER.debug("WHAT Desktop camera reply failed (%s)", type(err).__name__)
