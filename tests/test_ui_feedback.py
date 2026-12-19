"""Confirmed PC feedback and bounded, read-only HA entity lookup."""
import asyncio
import copy
import sys
from types import SimpleNamespace

import pytest
from test_protocol import SNAPSHOT
from test_remote import modules, make_coordinator
from what_under_test.api import WhatClient
from what_under_test.protocol import ProtocolError


def probe(**changes):
    return {"type": "ui_probe", "id": "a" * 32, "keys": ["1_0_1"], **changes}


@pytest.mark.parametrize("reading", ["1_0_1", "x" * 257, "x" * 512])
def test_feedback_does_not_replace_telemetry_or_send_commands(reading):
    async def run():
        client = WhatClient(None, "localhost", 48765, "token", "00" * 32)
        client.ui_feedback = True
        client.entity_resolver = lambda keys: ["sensor.renamed_temperature"] if keys == [reading] else []
        incoming = iter([probe(keys=[reading]), copy.deepcopy(SNAPSHOT)])
        sent = []
        async def receive():
            return next(incoming)
        async def send(data):
            sent.append(data)
        client._receive = receive
        client.ws = SimpleNamespace(send_json=send)
        assert (await client.receive_snapshot())["sensors"] == SNAPSHOT["sensors"]
        assert sent == [{"type": "ui_feedback", "id": "a" * 32,
                         "entities": ["sensor.renamed_temperature"]}]
        assert not client.commands and not client.pending
    asyncio.run(run())


@pytest.mark.parametrize("transport", ["websocket", "mqtt"])
def test_heartbeat_reports_current_capacity_without_lookup_keys(transport):
    from what_under_test import mqtt_transport

    async def run():
        client = WhatClient(None, "localhost", 48765, "token", "00" * 32)
        client.ui_feedback = True
        capacities = iter([(10000, 10000), (9999, 10000), None])
        client.entity_capacity = lambda: next(capacities)
        incoming = iter([probe(keys=[], id=i * 32) for i in "abc"] + [copy.deepcopy(SNAPSHOT)])
        sent = []

        async def receive():
            return next(incoming)

        async def send(message):
            if transport == "mqtt":
                packet = mqtt_transport.encode("token", "ha", "epoch", "session", len(sent) + 1, message)
                _, message = mqtt_transport.decode("token", "ha", packet)
            sent.append(message)

        client._receive = receive
        if transport == "mqtt":
            client.ws = mqtt_transport.MqttSocket(None, "pc", "token", "epoch")
            client.ws._publish = send
        else:
            client.ws = SimpleNamespace(send_json=send)
        await client.receive_snapshot()
        base = {"type": "ui_feedback", "entities": []}
        assert sent == [
            base | {"id": "a" * 32, "ha_enabled_entities": 10000, "ha_entity_limit": 10000},
            base | {"id": "b" * 32, "ha_enabled_entities": 9999, "ha_entity_limit": 10000},
            base | {"id": "c" * 32},
        ]

    asyncio.run(run())


@pytest.mark.parametrize("supported,frame", [
    (False, probe()), (True, probe(id="bad")), (True, probe(keys=["x"] * 17)),
    (True, probe(keys=[None])), (True, probe(keys=[""])), (True, probe(keys=["x" * 513])),
])
def test_feedback_requires_negotiation_and_bounded_keys(supported, frame):
    async def run():
        client = WhatClient(None, "localhost", 48765, "token", "00" * 32)
        client.ui_feedback = supported
        async def receive():
            return frame
        client._receive = receive
        with pytest.raises(ProtocolError):
            await client.receive_snapshot()
    asyncio.run(run())


def test_ui_probes_cannot_keep_stale_telemetry_alive():
    async def run():
        client = WhatClient(None, "localhost", 48765, "token", "00" * 32)
        client.ui_feedback = True
        client.timeout = .04
        async def receive():
            await asyncio.sleep(.005)
            return probe(keys=[])
        async def send(data):
            pass
        client._receive = receive
        client.ws = SimpleNamespace(send_json=send)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.receive_snapshot(), .2)
    asyncio.run(run())


def test_registry_count_is_bound_to_the_paired_entry_after_reconnect(modules):
    _, module = modules

    async def run():
        coordinator, _ = make_coordinator(module)
        counts = coordinator.hass.enabled_entity_counts = {"other-entry": 10000}
        assert coordinator.client.entity_capacity() == (0, 10000)
        counts[coordinator.entry.entry_id] = 10000
        reconnected = coordinator._new_client()
        assert reconnected.entity_capacity() == (10000, 10000)
        counts[coordinator.entry.entry_id] -= 1
        assert reconnected.entity_capacity() == (9999, 10000)

    asyncio.run(run())


@pytest.mark.parametrize("domain,key", [("sensor", "1_0_1"), ("image", "win_media_album_art")])
def test_lookup_uses_current_registry_names_and_only_this_pc(modules, monkeypatch, domain, key):
    _, module = modules
    async def run():
        coordinator, _ = make_coordinator(module)
        own = (domain, "what", f"{coordinator.entry.unique_id}_{key}")
        names = {own: f"{domain}.original"}
        registry = SimpleNamespace(
            async_get_entity_id=lambda domain, platform, unique: names.get((domain, platform, unique)),
            async_get=lambda entity_id: SimpleNamespace(config_entry_id=coordinator.entry.entry_id),
        )
        monkeypatch.setitem(sys.modules, "homeassistant.helpers.entity_registry",
                            SimpleNamespace(async_get=lambda hass: registry))
        assert coordinator.client.entity_resolver([key]) == [f"{domain}.original"]
        names[own] = f"{domain}.new_name"
        assert coordinator._new_client().entity_resolver([key]) == [f"{domain}.new_name"]
        assert coordinator._entity_ids([f"another_pc_{key}"]) == []
        registry.async_get = lambda entity_id: SimpleNamespace(config_entry_id="other-entry")
        assert coordinator._entity_ids([key]) == []
    asyncio.run(run())
