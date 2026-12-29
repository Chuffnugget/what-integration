"""Race and timeout regressions without a broker or a running Windows app."""
import asyncio
import copy
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
import test_protocol
from test_remote import modules, make_coordinator, IdleClient
from what_under_test.api import DecodedMessage, WhatClient
from what_under_test.protocol import ProtocolError, decode_json


@pytest.mark.parametrize("accepted", [True, False])
def test_activation_stops_at_its_reply_before_queued_album_art(accepted):
    async def run():
        client = WhatClient(None, "localhost", 1, "fixture", "00" * 32, "pc-1")
        client.deltas = client.transport_switch = True
        first = copy.deepcopy(test_protocol.SNAPSHOT) | {
            "sequence": 1, "connection_config": dict(test_protocol.CONNECTION_CONFIG),
        }
        initial = await client.stream.async_accept(first, "pc-1", True)
        incoming = asyncio.Queue()

        def delta(sequence, rows):
            return DecodedMessage(test_protocol.SNAPSHOT | {
                "type": "delta", "sequence": sequence, "base_sequence": sequence - 1,
                "removed": [], "sensors": rows,
            })

        async def send(request):
            assert request["type"] == "transport_activate"
            incoming.put_nowait(delta(2, []))
            incoming.put_nowait(DecodedMessage({
                "type": "command_result", "id": request["id"], "ok": accepted, "message": "declined",
            }))
            # A new cover requires an async decode. Cancelling a reader after
            # dequeue but before validation would lose the baseline for #4.
            incoming.put_nowait(delta(3, [test_protocol.album_row()]))
            incoming.put_nowait(delta(4, []))

        client.ws = SimpleNamespace(send_json=send, receive=incoming.get)
        async with asyncio.timeout(2):
            if accepted:
                activated = await client.activate_transport(initial)
                assert activated["sequence"] == 2
            else:
                with pytest.raises(ConnectionError, match="declined"):
                    await client.activate_transport(initial)
            assert incoming.qsize() == 2
            assert not client.pending
            if accepted:
                cover = await client.receive_snapshot()
                assert cover["sequence"] == 3
                assert cover.readings["win_media_album_art"]["value"] == test_protocol.COVER
                assert (await client.receive_snapshot())["sequence"] == 4

    asyncio.run(run())


def test_only_activated_route_changes_restart_preference(modules):
    _, module = modules

    async def run():
        base, _ = make_coordinator(module)
        base.entry.options = dict(direct_enabled=True, mqtt_enabled=True, direct_address_source="manual",
                                  preferred_transport="api")
        base.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, **kw: vars(entry).update(kw))
        requested = test_protocol.CONNECTION_CONFIG | {"preferred": "mqtt", "mqtt_enabled": True,
                                                       "remote_enabled": False}
        checking = copy.deepcopy(test_protocol.SNAPSHOT) | {"connection_config": requested}
        rollback = copy.deepcopy(test_protocol.SNAPSHOT) | {
            "connection_config": requested | {"revision": "f" * 32, "preferred": "api"}}
        active = module.WhatCoordinator(base.hass, base.entry)
        active._accept(checking)
        assert active._mqtt_requested and not active._mqtt_preferred
        assert base.entry.options["preferred_transport"] == "api"
        # Losing the socket during verification must not strand reconnect on an offer-only queue.
        peer = IdleClient()
        peer.connect = AsyncMock(return_value=({}, rollback))
        active._new_client = lambda: peer
        assert (await asyncio.wait_for(active._connect_or_offer(), 1))[0] is peer
        await active.async_stop()
        for frame in (checking, rollback):
            restarted = module.WhatCoordinator(base.hass, base.entry)
            restarted.client.connect = AsyncMock(return_value=({}, frame))
            await restarted.async_connect()
            restarted.client.connect.assert_awaited_once()
            assert restarted.last_update_success and base.entry.options["preferred_transport"] == "api"
            await restarted.async_stop()
        confirmed = module.WhatCoordinator(base.hass, base.entry)
        confirmed.transport = "mqtt"
        confirmed._accept(checking, activated=True)
        assert base.entry.options["preferred_transport"] == "mqtt"
        confirmed._accept(rollback)
        assert not confirmed._mqtt_requested and confirmed._mqtt_preferred
        assert base.entry.options["preferred_transport"] == "mqtt"
        confirmed.transport = "local"
        confirmed._accept(rollback, activated=True)
        assert base.entry.options["preferred_transport"] == "api"
        await confirmed.async_stop()

    asyncio.run(run())


@pytest.mark.parametrize("reject", [True, False])
def test_handover_preserves_completed_and_inflight_reads(modules, reject):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        old = c.client = IdleClient()
        incoming = asyncio.Queue()
        old.receive_snapshot = incoming.get
        c.hass.bus = SimpleNamespace(async_fire=Mock())
        click = dict(id="c" * 32, notification_id="timer", action="OK", reply="", created=100)

        def frame(n):
            row = dict(id="win_audio_muted", kind="binary", source="windows", type=0, name="Muted",
                       group="Audio", unit="", state_class="", available=True, value=n == 2)
            return dict(test_protocol.SNAPSHOT, sequence=n, sensors=[row], sent_at=100,
                        controls={"notifications_enabled": True}, notifications={"events": [click] if n > 1 else []})

        c._accept(frame(1))
        c._accept = Mock(wraps=c._accept)
        started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        candidate = IdleClient()

        async def activation(data):
            started.set()
            await release.wait()
            if reject:
                raise ConnectionError("declined")
            return data
        candidate.activate_transport = activation
        incoming.put_nowait(frame(2))
        c._remote_queue.put_nowait((candidate, {}, frame(4), done))
        c._task = asyncio.create_task(c._run())
        try:
            async with asyncio.timeout(2):
                await started.wait()
                assert c.readings["win_audio_muted"]["value"] is True
                c.hass.bus.async_fire.assert_called_once()
                incoming.put_nowait(frame(3))
                while c.data.get("sequence") != 3:
                    await asyncio.sleep(0)
                release.set()
                while not candidate.closed and c.client is old:
                    await asyncio.sleep(0)
            assert [call.args[0]["sequence"] for call in c._accept.call_args_list] == (
                [2, 3] if reject else [2, 3, 4])
            assert c.readings["win_audio_muted"]["value"] is False
            c.hass.bus.async_fire.assert_called_once()
            assert (c.client is old) == reject and done.is_set() == reject
        finally:
            release.set()
            await c.async_stop()

    asyncio.run(run())


@pytest.mark.parametrize("connected", [False, True], ids=["reconnect", "handover"])
@pytest.mark.parametrize("phase", ["queued", "activating", "retiring"])
def test_closed_replacement_never_publishes_its_snapshot(modules, connected, phase):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        old = c.client = IdleClient()
        if connected:
            c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        else:
            await old.close()
        replacement = IdleClient()
        frame = copy.deepcopy(test_protocol.SNAPSHOT)
        frame["sensors"][0]["value"] = 99
        finished = asyncio.Event()
        offer = (replacement, {}, frame, finished)

        async def activate(data):
            if phase == "activating":
                await replacement.close()
            return data

        replacement.activate_transport = AsyncMock(side_effect=activate)
        if phase == "queued":
            replacement.ws = SimpleNamespace(closed=True)
        elif phase == "retiring":
            async def retire():
                await replacement.close()
                await IdleClient.close(old)
            old.close = retire
        if connected:
            c._remote_queue.put_nowait(offer)
        else:
            c._connect_or_offer = AsyncMock(return_value=offer)
        c._task = asyncio.create_task(c._run())
        try:
            async with asyncio.timeout(3):
                while not finished.is_set() and c.client is not replacement:
                    await asyncio.sleep(.005)
                assert c.client is old and finished.is_set() and replacement.closed
                assert replacement.activate_transport.await_count == (phase != "queued")
                assert c.last_update_success is (connected and phase != "retiring")
                assert old.closed is not c.last_update_success
                assert c.readings.get("1_0_1", {}).get("value") != 99
                healthy = IdleClient()
                c._remote_queue.put_nowait((healthy, {}, copy.deepcopy(test_protocol.SNAPSHOT), asyncio.Event()))
                while c.client is not healthy:
                    await asyncio.sleep(.005)
                assert c.last_update_success
        finally:
            await c.async_stop()

    asyncio.run(run())


def test_socket_gone_after_initial_publication_marks_pc_offline(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.client = IdleClient()
        c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        await c.client.close()
        c._task = asyncio.create_task(c._run())
        try:
            async with asyncio.timeout(.5):
                while c.last_update_success:
                    await asyncio.sleep(0)
            assert not c._reader and c.connection_started is None
        finally:
            await c.async_stop()

    asyncio.run(run())


def test_closed_offers_cannot_restart_active_freshness_deadline(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        old = c.client = IdleClient()
        deadline = asyncio.Event()
        async def receive():
            await deadline.wait()
            raise TimeoutError
        old.receive_snapshot = AsyncMock(side_effect=receive)
        c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        c._task = asyncio.create_task(c._run())
        try:
            async with asyncio.timeout(2):
                for _ in range(4):
                    rejected = IdleClient()
                    rejected.ws = SimpleNamespace(closed=True)
                    finished = asyncio.Event()
                    c._remote_queue.put_nowait((rejected, {}, {}, finished))
                    await finished.wait()
                    assert c.client is old and c.last_update_success
                old.receive_snapshot.assert_awaited_once()
                deadline.set()
                while c.last_update_success:
                    await asyncio.sleep(0)
                assert old.closed
        finally:
            await c.async_stop()
    asyncio.run(run())


@pytest.mark.parametrize("payload", [
    '{"type":"hello","type":"snapshot"}', '{"value":NaN}', '{"value":Infinity}',
    '[' * 40 + '0' + ']' * 40, b'\xff',
], ids=["duplicate-key", "nan", "infinity", "deep-nesting", "invalid-utf8"])
def test_reject_ambiguous_or_malformed_json(payload):
    with pytest.raises(ProtocolError):
        decode_json(payload)


@pytest.mark.parametrize("outcome", ["direct_retry", "remote_fallback", "cancel"])
def test_initial_activation_failure_closes_authenticated_socket(modules, outcome):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.entry.options["remote_enabled"] = outcome == "remote_fallback"
        activating = asyncio.Event()

        class Candidate(IdleClient):
            async def connect(self):
                return {"name": "PC"}, copy.deepcopy(test_protocol.SNAPSHOT)

            async def activate_transport(self, data):
                activating.set()
                if outcome == "cancel":
                    await asyncio.Event().wait()
                raise TimeoutError("activation timed out")

        c.client = Candidate()
        attempt = asyncio.create_task(c.async_connect())
        await asyncio.wait_for(activating.wait(), 1)
        if outcome == "cancel":
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        elif outcome == "direct_retry":
            with pytest.raises(module.ConfigEntryNotReady):
                await attempt
        else:
            await attempt
            assert not c.last_update_success
            assert c.data["sensors"] == []
        assert c.client.closed
        assert c.client.ws is None

    asyncio.run(run())


@pytest.mark.parametrize("code", [1001, 1008])
def test_only_definitive_pairing_rejection_starts_reauthentication(modules, code):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        socket = SimpleNamespace(closed=False, close_code=code, send_json=AsyncMock(), close=AsyncMock(),
                                 receive=AsyncMock(return_value=SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=code)))
        c.client.session = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
        if code == 1008:
            with pytest.raises(module.ConfigEntryAuthFailed):
                await c.async_connect(restore_offline=True)
            assert c.health.failures[-1]["reason"] == "authentication_rejected"
        else:
            await c.async_connect(restore_offline=True)
            assert not c.last_update_success and not c._reauth_required
            assert c.health.failures[-1]["reason"] == "connection_error"
            c.client.connect = AsyncMock(return_value=({"name": "PC"}, copy.deepcopy(test_protocol.SNAPSHOT)))
            await c.async_connect()
            assert c.last_update_success

    asyncio.run(run())


@pytest.mark.parametrize("route", ["local", "remote", "mqtt"])
@pytest.mark.parametrize("reconnect", [False, True])
def test_activation_failure_and_recovery_belong_to_the_attempted_route(modules, route, reconnect):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.client = IdleClient()
        if reconnect:
            await c.client.close()
        else:
            c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        rejected = IdleClient()
        rejected.transport = route
        rejected.activate_transport = AsyncMock(side_effect=ProtocolError("activation failed"))
        offer = (rejected, {"name": "PC"}, copy.deepcopy(test_protocol.SNAPSHOT), asyncio.Event())
        if reconnect:
            c._connect_or_offer = AsyncMock(return_value=offer)
        else:
            c._remote_queue.put_nowait(offer)
        c._task = asyncio.create_task(c._run())
        try:
            await asyncio.wait_for(offer[-1].wait(), 3)
            assert rejected.closed
            assert c.health.failures[-1]["route"] == route
            assert c.health.issues == {(route, "invalid_data")}
            other = "local" if route != "local" else "remote"
            c.health.failed(other, ProtocolError("unrelated"))
            accepted = IdleClient()
            accepted.transport = route
            c._remote_queue.put_nowait((accepted, {}, copy.deepcopy(test_protocol.SNAPSHOT), asyncio.Event()))
            async with asyncio.timeout(1):
                while c.client is not accepted:
                    await asyncio.sleep(0)
            assert c.last_update_success
            assert c.health.issues == {(other, "invalid_data")}
        finally:
            await c.async_stop()

    asyncio.run(run())


def test_alternate_route_interrupts_stalled_direct_connect(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        started = asyncio.Event()

        class Stalled(IdleClient):
            async def connect(self):
                started.set()
                await asyncio.Event().wait()

        old = Stalled()
        c._new_client = lambda: old
        task = asyncio.create_task(c._connect_or_offer())
        await started.wait()
        replacement = IdleClient()
        finished = asyncio.Event()
        offer = (replacement, {}, copy.deepcopy(test_protocol.SNAPSHOT), finished)
        c._remote_queue.put_nowait(offer)
        assert await asyncio.wait_for(task, .5) == offer
        assert old.closed and not replacement.closed
        await replacement.close()

    asyncio.run(run())


def test_cancel_connect_race_releases_all_sockets(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        closing = asyncio.Event()

        class Stalled(IdleClient):
            async def connect(self):
                await asyncio.Event().wait()
            async def close(self):
                if not closing.is_set():
                    closing.set()
                    await asyncio.Event().wait()
                await super().close()

        candidate = Stalled()
        c._new_client = lambda: candidate
        replacement = IdleClient()
        finished = asyncio.Event()
        c._remote_queue.put_nowait((replacement, {}, {}, finished))
        task = asyncio.create_task(c._connect_or_offer())
        await asyncio.wait_for(closing.wait(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert candidate.closed and replacement.closed and finished.is_set()

    asyncio.run(run())


def test_planned_handover_preserves_availability_and_clears_withheld_readings(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.client = IdleClient()
        c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        uptime = c.connection_started
        changes = []
        set_error = c.async_set_update_error
        c.async_set_update_error = lambda error: (changes.append(error), set_error(error))
        c._task = asyncio.create_task(c._run())
        try:
            for route in ("mqtt", "remote", "local", "mqtt"):
                replacement = IdleClient()
                replacement.transport = route
                data = copy.deepcopy(test_protocol.SNAPSHOT)
                if route == "mqtt":
                    data["sensors"] = []  # This route does not share the previous reading.
                c._remote_queue.put_nowait((replacement, {"name": "PC"}, data, asyncio.Event()))
                async with asyncio.timeout(1):
                    while c.client is not replacement:
                        await asyncio.sleep(0)
                assert c.last_update_success and c.connection_started == uptime
                assert bool(c.readings) == (route != "mqtt")
            assert not changes
        finally:
            await c.async_stop()

    asyncio.run(run())


@pytest.mark.parametrize("reconnect", [False, True])
@pytest.mark.parametrize("initial_binary", [False, True])
def test_replacement_reading_moves_between_sensor_platforms(modules, reconnect, initial_binary):
    from what_under_test.protocol import StreamState
    from what_under_test.reading_platform import setup_readings

    _, module = modules
    c, _ = make_coordinator(module)
    listeners, registered = [], []
    c.async_add_listener = listeners.append
    entry = SimpleNamespace(runtime_data=c, async_on_unload=Mock())
    for binary in (False, True):
        setup_readings(entry, registered.extend, lambda _, key, row: (key, row["kind"]), binary=binary)

    def deliver(stream, frame):
        c._accept(stream.accept(frame, "pc-1", True))
        for discover in listeners:
            discover()

    # The PC may replace an SDK property while HA sees no intermediate removal.
    key = "icue_device_6"
    number = dict(id=key, source="icue", group="Device", name="Property", kind="number",
                  unit="", type=0, available=True, value=1)
    flag = number | {"kind": "binary", "value": True}
    before, after = (flag, number) if initial_binary else (number, flag)
    stream = StreamState()
    snapshot = test_protocol.SNAPSHOT | {"sequence": 1}
    deliver(stream, snapshot | {"sensors": [before]})
    assert registered == [(key, before["kind"])]
    if reconnect:
        c.async_set_update_error(module.UpdateFailed("offline"))
        deliver(StreamState(), snapshot | {"sensors": [after]})
    else:
        deliver(stream, snapshot | {"type": "delta", "sequence": 2, "base_sequence": 1,
                                    "sensors": [after], "removed": []})
    assert registered == [(key, before["kind"]), (key, after["kind"])]
    # Disabling and re-enabling the original module must reuse the old entity.
    deliver(StreamState(), snapshot | {"sensors": []})
    deliver(StreamState(), snapshot | {"sensors": [before]})
    assert len(registered) == 2


def test_diagnostics_use_counts_without_rescanning_catalogue(modules):
    from what_under_test.connection_info import connection_info
    _, module = modules
    c, _ = make_coordinator(module)
    c._accept(copy.deepcopy(test_protocol.SNAPSHOT))

    class NoScan(dict):
        def values(self):
            raise AssertionError("Diagnostics rescanned the sensor catalogue")

    c.readings = NoScan(c.readings)
    for _ in range(10):
        assert connection_info(c)["published_entities"] == 1
        assert connection_info(c)["unavailable_readings"] == 0


def test_command_send_is_bounded_and_debug_log_excludes_payload(caplog):
    caplog.set_level(logging.DEBUG, logger="what_under_test.api")

    async def run():
        client = WhatClient(None, "localhost", 1, "private-token", "00" * 32, "test-pc")

        class Socket:
            closed = False
            async def send_json(self, message):
                await asyncio.Event().wait()
            async def close(self):
                self.closed = True

        client.ws, client.commands = Socket(), True
        with pytest.raises(TimeoutError):
            await client.command("shell", {"command": "private-command"}, timeout=.02)
        assert not client.pending
        await client.close()

    asyncio.run(run())
    assert "not retried" in caplog.text
    assert "private-token" not in caplog.text and "private-command" not in caplog.text


def test_command_replies_cannot_hide_missing_telemetry():
    async def run():
        client = WhatClient(None, "localhost", 1, "token", "00" * 32)
        client.timeout = .03

        async def reply():
            await asyncio.sleep(.005)
            return {"type": "command_result", "id": "late", "ok": True, "message": "Done"}

        client._receive = reply
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.receive_snapshot(), .5)

    asyncio.run(run())


@pytest.mark.parametrize("replacement_fails", [False, True])
def test_planned_handover_receives_existing_command_reply(modules, replacement_fails):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        old = c.client
        incoming = asyncio.Queue()
        sent = []

        class Socket:
            closed = False
            async def send_json(self, message):
                sent.append(message)
            async def close(self):
                self.closed = True

        old.ws, old.commands = Socket(), True
        old._receive = incoming.get
        c._accept(copy.deepcopy(test_protocol.SNAPSHOT))
        c._task = asyncio.create_task(c._run())
        command = asyncio.create_task(old.command("volume", {"value": 50}))
        try:
            await asyncio.sleep(0)
            replacement = IdleClient()
            c._remote_queue.put_nowait((replacement, {}, copy.deepcopy(test_protocol.SNAPSHOT), asyncio.Event()))
            await asyncio.sleep(.02)
            assert c.client is old and old.ws is not None
            if replacement_fails:
                replacement.ws = SimpleNamespace(closed=True)
            await incoming.put({"type": "command_result", "id": sent[0]["id"], "ok": True, "message": "Done"})
            assert (await asyncio.wait_for(command, 1))["ok"]
            async with asyncio.timeout(1):
                while True:
                    if replacement_fails and replacement.closed:
                        break
                    if not replacement_fails and c.client is replacement:
                        break
                    await asyncio.sleep(0)
            assert len(sent) == 1 and c.last_update_success
            if replacement_fails:
                assert c.client is old
        finally:
            await c.async_stop()
            await asyncio.gather(command, return_exceptions=True)

    asyncio.run(run())


def test_inflight_configuration_cannot_restart_a_probe_during_unload(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.client = IdleClient()
        c.entry.options.update(remote_enabled=True, mqtt_enabled=False, preferred_transport="api")
        c._applied_options = dict(c.entry.options)
        started = []

        def create_task(coro, name):
            task = asyncio.create_task(coro, name=name)
            started.append(task)
            return task

        c.hass.async_create_background_task = create_task
        c.start()
        await asyncio.sleep(0)
        original = list(started)
        # This callback runs after cancellation but before async_stop resumes
        # from gather(). The stream still owns the connection at this point.
        def last_frame(task):
            c._accept(copy.deepcopy(test_protocol.SNAPSHOT) | {"connection_config": test_protocol.CONNECTION_CONFIG})

        c._probe_task.add_done_callback(last_frame)
        await c.async_stop()
        assert c._connection_revision == test_protocol.CONNECTION_CONFIG["revision"]
        assert started == original and all(task.done() for task in started)
        await asyncio.wait_for(c._probe_local(), .5)

    asyncio.run(run())


def test_remote_only_waits_without_direct_retries(modules):
    _, module = modules

    async def run():
        c, _ = make_coordinator(module)
        c.entry.options = {"remote_enabled": True, "direct_enabled": False}

        def unexpected_client():
            raise AssertionError("Remote-only pairing must not probe an address")

        c._new_client = unexpected_client
        await c.async_connect()
        assert not c.last_update_success
        assert c.data["sensors"] == []
        task = asyncio.create_task(c._connect_or_offer())
        await asyncio.sleep(.01)
        assert not task.done()
        offer = (IdleClient(), {}, copy.deepcopy(test_protocol.SNAPSHOT), None)
        c._remote_queue.put_nowait(offer)
        assert await asyncio.wait_for(task, .5) == offer

    asyncio.run(run())


@pytest.mark.parametrize(("source", "host", "options", "learned"), [
    ("learned", "localhost", {"mqtt_enabled": True}, True),
    (None, "localhost", {"mqtt_enabled": True}, True),  # legacy MQTT pairing
    ("manual", "paired.host", {"direct_enabled": True}, False),
    (None, "paired.host", {"direct_enabled": True}, False),  # ambiguous legacy address
    ("disabled", "localhost", {"remote_enabled": True, "direct_enabled": False}, False),
    (None, "localhost", {"remote_enabled": True, "direct_enabled": False}, False),
])
def test_only_learned_direct_endpoint_follows_address_and_port(modules, source, host, options, learned):
    _, module = modules
    c, _ = make_coordinator(module)
    c.entry.data = dict(c.entry.data) | {"host": host, "port": 9000}
    c.entry.options = dict(options)
    if source:
        c.entry.options["direct_address_source"] = source
    c._applied_entry_data, c._applied_options = dict(c.entry.data), dict(c.entry.options)
    def update(entry, *, data, options):
        entry.data, entry.options = data, options
    c.hass.config_entries = SimpleNamespace(async_update_entry=update)
    config = test_protocol.CONNECTION_CONFIG | {"fingerprint": c.entry.data["fingerprint"]}
    for address, port in [("192.0.2.11", 48765), ("192.0.2.23", 48766)]:
        c._sync_transport_configuration(config | {"direct_host": address, "direct_port": port})
        assert (c.entry.data["host"], c.entry.data["port"]) == ((address, port) if learned else (host, 9000))
        assert c.entry.options["direct_enabled"] is (learned or host != "localhost")
    saved = dict(c.entry.data)
    c._sync_transport_configuration(config | {"direct_host": "192.0.2.99", "fingerprint": "ff" * 32})
    assert c.entry.data == saved


def test_connection_sync_preserves_pending_manual_pairing_change(modules):
    _, module = modules
    c, _ = make_coordinator(module)
    c.entry.data = dict(c.entry.data) | {"token": "replacement-token"}
    before = dict(c.entry.options)
    c._sync_transport_configuration(test_protocol.CONNECTION_CONFIG)
    assert not c.configuration_is_applied()
    assert c.entry.options == before
    assert c.entry.data["token"] == "replacement-token"
