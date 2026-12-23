"""Exercise a real Desktop session with synthetic video, including slow and lost consumers."""
import asyncio
import base64
import uuid
from unittest.mock import patch

import pytest

from custom_components.what.desktop_bridge import DesktopBridge
from custom_components.what.desktop_catalog import VIEW, VIEW_ALL

pytestmark = pytest.mark.asyncio
ENTITY = "camera.k2"


class Socket:
    def __init__(self):
        self.frames = asyncio.Queue()

    async def send_json(self, message):
        self.frames.put_nowait(message)

    async def receive(self):
        return await asyncio.wait_for(self.frames.get(), 2)


def request(op="camera_open", **params):
    return {"id": uuid.uuid4().hex, "op": op, "fps": 24, "binding": {"entity_id": ENTITY}, **params}


def session(hass, entry, *, remote=False):
    hass.states.async_set(ENTITY, "idle", {"access_token": "private"})
    hass.config_entries.async_update_entry(entry, options={VIEW: [ENTITY], VIEW_ALL: False})
    return DesktopBridge(hass, entry, Socket(), remote=remote)


async def pictures(hass, entity_id, fps):
    assert entity_id == ENTITY
    assert fps == 24
    for n in range(255):
        yield b"\xff\xd8\xff" + bytes([n]) + b"\xff\xd9"


async def test_one_connection_flow_control_and_cancel(flow_hass, paired_entry):
    bridge = session(flow_hass, paired_entry)
    finished = asyncio.Event()
    starts = []

    async def continuous(*args):
        starts.append(args)
        try:
            async for frame in pictures(*args):
                yield frame
        finally:
            finished.set()

    async def read(n):
        msg = await bridge.ws.receive()
        assert msg["type"] == "desktop_camera" and msg["id"] == identifier and msg["seq"] == n
        assert set(msg) == {"type", "id", "seq", "image"}
        assert msg["image"].startswith("data:image/jpeg;base64,")
        assert base64.b64decode(msg["image"].split(",")[1])[3] == n - 1

    msg = request()
    identifier = msg["id"]
    with patch("custom_components.what.desktop_camera.camera_frames", continuous):
        try:
            await bridge.submit(msg)
            await read(1)
            await read(2)
            for target, seq in ((identifier, True), (identifier, -1), (identifier, 3),
                                (identifier, {}), ("unknown", 1), (None, 2)):
                await bridge.submit(request("camera_ack", target=target, seq=seq))
            await asyncio.sleep(0)
            assert bridge.ws.frames.empty()
            for n in range(1, 61):
                ack = request("camera_ack", target=identifier, seq=n)
                await bridge.submit(ack)
                await bridge.submit(ack)
                await read(n + 2)
                assert bridge.ws.frames.empty()
            assert len(starts) == len(bridge.recent) == 1
            await bridge.submit(request("cancel", target=identifier))
            assert (await bridge.ws.receive())["ok"]
            await asyncio.wait_for(finished.wait(), 2)
        finally:
            await bridge.close()
    assert not bridge.cameras and not bridge.cancelable and bridge.ws.frames.empty()


@pytest.mark.parametrize("remote,change", [
    (True, {}), (False, {"fps": True}), (False, {"fps": 999}),
    (False, {"binding": {"entity_id": "camera.secret"}}),
    (False, {"binding": {"entity_id": "sensor.k2"}}),
    (False, {"expected_registry_id": "swapped"}),
    (False, {"binding": {"url": "https://invalid.example"}}),
])
async def test_grant_and_route_precede_provider(flow_hass, paired_entry, remote, change):
    bridge = session(flow_hass, paired_entry, remote=remote)
    flow_hass.states.async_set("sensor.k2", "42")
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [ENTITY, "sensor.k2"], VIEW_ALL: False})
    with patch("custom_components.what.desktop_camera.camera_frames") as source:
        try:
            await bridge.submit(request(**change))
            reply = await bridge.ws.receive()
            assert not reply["ok"] and reply["code"] in ("forbidden", "stream_unavailable")
            source.assert_not_called()
        finally:
            await bridge.close()


@pytest.mark.parametrize("cause", ["revoke", "offline"])
async def test_no_late_video_after_access_change(flow_hass, paired_entry, cause):
    bridge = session(flow_hass, paired_entry)
    started = asyncio.Event()

    async def source(*args):
        started.set()
        async for frame in pictures(*args):
            yield frame

    with patch("custom_components.what.desktop_camera.camera_frames", source):
        try:
            async with bridge.send_lock:
                await bridge.submit(request())
                await asyncio.wait_for(started.wait(), 2)
                if cause == "offline":
                    flow_hass.states.async_set(ENTITY, "unavailable")
                else:
                    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [], VIEW_ALL: False})
            reply = await bridge.ws.receive()
            assert reply["code"] == "forbidden" and "image" not in reply
            assert bridge.ws.frames.empty()
        finally:
            await bridge.close()


@pytest.mark.parametrize("cause", ["revoke", "restore", "offline"])
async def test_recheck_camera_before_resuming_after_credit_wait(flow_hass, paired_entry, cause):
    bridge = session(flow_hass, paired_entry)
    msg = request()
    reads = []
    closed = asyncio.Event()

    async def paused_feed(*args):
        try:
            async for image in pictures(*args):
                reads.append(len(reads) + 1)
                yield image
        finally:
            closed.set()

    with patch("custom_components.what.desktop_camera.camera_frames", paused_feed):
        try:
            await bridge.submit(msg)
            for seq in (1, 2):
                assert (await bridge.ws.receive())["seq"] == seq
            if cause == "offline":
                flow_hass.states.async_set(ENTITY, "unavailable")
            else:
                saved = dict(paired_entry.options)
                flow_hass.config_entries.async_update_entry(paired_entry, options={**saved, VIEW: []})
                if cause == "restore":
                    flow_hass.config_entries.async_update_entry(paired_entry, options=saved)
            await bridge.submit(request("camera_ack", target=msg["id"], seq=1))
            packet = await bridge.ws.receive()
            assert packet["code"] == "forbidden" and "image" not in packet
            assert closed.is_set() and bridge.ws.frames.empty()
            assert reads == [1, 2]
        finally:
            await bridge.close()


@pytest.mark.parametrize("update", ["standby", "revoke", "restore", "offline"])
async def test_transport_change_during_camera_delivery(flow_hass, paired_entry, update):
    from custom_components.what.coordinator import WhatCoordinator

    flow_hass.states.async_set(ENTITY, "idle")
    cfg = {VIEW: [ENTITY], VIEW_ALL: False, "remote_enabled": False, "mqtt_enabled": False,
           "preferred_transport": "api", "direct_address_source": "manual"}
    flow_hass.config_entries.async_update_entry(paired_entry, options=cfg)
    with patch("custom_components.what.coordinator.async_get_clientsession"):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    bridge = coordinator._desktop_session(Socket())
    message = request()
    try:
        with patch("custom_components.what.desktop_camera.camera_frames", pictures):
            await bridge.submit(message)
            for seq in (1, 2):
                assert (await bridge.ws.receive())["seq"] == seq
            for seq, enabled in enumerate((True, False, True), 1):
                async with bridge.send_lock:
                    await bridge.submit(request("camera_ack", target=message["id"], seq=seq))
                    await asyncio.sleep(0)
                    coordinator._sync_transport_configuration({
                        "revision": seq, "preferred": "api", "remote_enabled": enabled, "mqtt_enabled": False,
                    })
                    assert coordinator.configuration_is_applied() and coordinator.transport == "local"
                    assert dict(paired_entry.options) == dict(cfg, remote_enabled=enabled)
                    if update == "offline":
                        flow_hass.states.async_set(ENTITY, "unavailable")
                    elif update in ("revoke", "restore"):
                        saved = dict(paired_entry.options)
                        flow_hass.config_entries.async_update_entry(paired_entry, options={**saved, VIEW: []})
                        if update == "restore":
                            flow_hass.config_entries.async_update_entry(paired_entry, options=saved)
                packet = await bridge.ws.receive()
                assert packet["id"] == message["id"]
                if update != "standby":
                    assert packet["code"] == "forbidden" and "image" not in packet
                    break
                assert packet["type"] == "desktop_camera" and packet["seq"] == seq + 2
    finally:
        await bridge.close()


async def test_camera_cap_stall_and_disconnect(flow_hass, paired_entry):
    bridge = session(flow_hass, paired_entry)
    with (patch("custom_components.what.desktop_camera.camera_frames", pictures),
          patch("custom_components.what.desktop_video.STALL_TIMEOUT", 0.3)):
        try:
            for _ in range(2):
                await bridge.submit(request())
                for seq in (1, 2):
                    assert (await bridge.ws.receive())["seq"] == seq
            await bridge.submit(request())
            assert (await bridge.ws.receive())["code"] == "stream_unavailable"
            for _ in range(2):
                assert (await bridge.ws.receive())["code"] == "stream_unavailable"
            await asyncio.sleep(0)
            assert not bridge.cameras
            await bridge.submit(request())
            assert (await bridge.ws.receive())["seq"] == 1
        finally:
            await bridge.close()
    assert not bridge.cameras and not bridge.cancelable


@pytest.mark.parametrize("outcome", ["swap", "already_stopping", "cancel_waiter", "revoke", "timeout", "close"])
async def test_camera_handoff_during_slow_teardown(flow_hass, paired_entry, outcome):
    bridge = session(flow_hass, paired_entry)
    retiring = asyncio.Event()
    release = asyncio.Event()
    readers = set()
    starts = []

    async def slow_close(*args):
        index = len(starts)
        starts.append(len(readers))
        readers.add(index)
        try:
            async for frame in pictures(*args):
                yield frame
        finally:
            if index == 0:
                retiring.set()
                await release.wait()
            readers.remove(index)

    first, second, replacement = request(), request(), request()
    with (patch("custom_components.what.desktop_camera.camera_frames", slow_close),
          patch("custom_components.what.desktop_video.HANDOFF_TIMEOUT", 0.3 if outcome == "timeout" else 6)):
        try:
            for msg in (first, second):
                await bridge.submit(msg)
                for _ in range(2):
                    assert (await bridge.ws.receive())["id"] == msg["id"]

            # Back-to-back commands can arrive before the cancelled reader has
            # even started closing. The replacement must not block submit().
            if outcome == "already_stopping":
                bridge.cancelable[first["id"]].cancel()
                await asyncio.wait_for(retiring.wait(), 2)
            await bridge.submit(request("cancel", target=first["id"]))
            await bridge.submit(replacement)
            assert (await bridge.ws.receive())["ok"]
            await asyncio.wait_for(retiring.wait(), 2)
            assert set(bridge.cameras) == {second["id"], replacement["id"]}
            assert starts == [0, 1]
            # The other live feed remains responsive and a third is refused.
            await bridge.submit(request("camera_ack", target=second["id"], seq=1))
            assert (await bridge.ws.receive())["seq"] == 3
            await bridge.submit(request())
            assert (await bridge.ws.receive())["code"] == "stream_unavailable"

            if outcome == "close":
                closing = asyncio.create_task(bridge.close())
                await asyncio.sleep(0)
                release.set()
                await asyncio.wait_for(closing, 2)
                assert starts == [0, 1]
            else:
                if outcome == "cancel_waiter":
                    await bridge.submit(request("cancel", target=replacement["id"]))
                    assert (await bridge.ws.receive())["ok"]
                    replacement = request()
                    await bridge.submit(replacement)
                elif outcome == "revoke":
                    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [], VIEW_ALL: False})
                elif outcome == "timeout":
                    reply = await bridge.ws.receive()
                    assert reply["id"] == replacement["id"] and reply["code"] == "busy"
                    assert starts == [0, 1]
                    replacement = request()
                    await bridge.submit(replacement)
                release.set()
                reply = await bridge.ws.receive()
                assert reply["id"] == replacement["id"]
                if outcome == "revoke":
                    assert reply["code"] == "forbidden" and starts == [0, 1]
                else:
                    assert reply["seq"] == 1 and (await bridge.ws.receive())["seq"] == 2
                    assert starts == [0, 1, 1]
        finally:
            release.set()
            await asyncio.wait_for(bridge.close(), 2)
    assert not readers and not bridge.tasks and not bridge.cameras and not bridge.cancelable
    assert bridge.ws.frames.empty()


async def test_repeated_camera_pair_switches(flow_hass, paired_entry):
    bridge = session(flow_hass, paired_entry)
    active = peak = 0

    async def feed(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            async for frame in pictures(*args):
                yield frame
        finally:
            await asyncio.sleep(0)
            active -= 1

    pair = []
    with patch("custom_components.what.desktop_camera.camera_frames", feed):
        try:
            for _ in range(16):
                for msg in pair:
                    await bridge.submit(request("cancel", target=msg["id"]))
                previous = pair
                pair = [request(), request()]
                for msg in pair:
                    await bridge.submit(msg)
                for _ in previous:
                    assert (await bridge.ws.receive())["ok"]
                frames = [await bridge.ws.receive() for _ in range(4)]
                assert {(frame["id"], frame["seq"]) for frame in frames} == {
                    (msg["id"], seq) for msg in pair for seq in (1, 2)
                }
        finally:
            await asyncio.wait_for(bridge.close(), 2)
    assert peak == 2 and active == 0
    assert not bridge.tasks and not bridge.cameras and not bridge.cancelable


async def test_camera_error_does_not_leak_provider_data(flow_hass, paired_entry, caplog):
    bridge = session(flow_hass, paired_entry)

    async def broken(*args):
        yield b"\xff\xd8\xffa\xff\xd9"
        raise OSError("rtsp://user:private@invalid.example")

    with patch("custom_components.what.desktop_camera.camera_frames", broken):
        try:
            await bridge.submit(request())
            assert (await bridge.ws.receive())["seq"] == 1
            reply = await bridge.ws.receive()
            assert reply["code"] == "stream_unavailable"
            assert "private" not in str(reply) + caplog.text
        finally:
            await bridge.close()
