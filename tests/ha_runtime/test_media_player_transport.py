"""Transport controls on the Windows media player entity reach the PC as commands."""
import asyncio
import copy
import shutil
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotSupported
from homeassistant import loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.config_entries import ConfigEntry, ConfigEntries, ConfigEntryState
from homeassistant.setup import async_setup_component
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame as ha_frame

CAPABILITIES = {
    "win_media_can_play": True,
    "win_media_can_pause": True,
    "win_media_can_stop": True,
    "win_media_can_next": True,
    "win_media_can_previous": True,
    "win_media_can_seek": True,
    "win_media_can_shuffle": True,
    "win_media_can_repeat": True,
}

# HA service -> (expected command action, extra service data, expected args)
TRANSPORT = [
    ("media_play", {}, "play", {}),
    ("media_pause", {}, "pause", {}),
    ("media_stop", {}, "stop", {}),
    ("media_next_track", {}, "next", {}),
    ("media_previous_track", {}, "previous", {}),
    ("media_seek", {"seek_position": 42.0}, "seek", {"value": 42.0}),
    ("shuffle_set", {"shuffle": True}, "shuffle", {"value": True}),
    ("repeat_set", {"repeat": "all"}, "repeat", {"value": "all"}),
]


def _media_player_state(hass):
    return next(s for s in hass.states.async_all("media_player") if "windows_media" in s.entity_id)


@pytest.mark.asyncio
async def test_media_transport_services_send_matching_pc_commands(tmp_path, unused_tcp_port, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "tests"))
    from test_protocol import SNAPSHOT, APP

    shutil.copytree(root / "custom_components", tmp_path / "custom_components",
                    ignore=shutil.ignore_patterns("__pycache__"))
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    loader.async_setup(hass)
    ha_frame.async_setup(hass)
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    hass.auth = await auth_manager_from_config(hass, [{"type": "homeassistant"}], [])
    entry = ConfigEntry(
        domain="what", title="Media PC", unique_id="media-pc", version=1, minor_version=1,
        data={"host": "127.0.0.1", "port": 1, "token": "a" * 64, "fingerprint": "00" * 32},
        options={"remote_enabled": False}, source="user",
        discovery_keys=MappingProxyType({}), subentries_data=[])
    frame = copy.deepcopy(SNAPSHOT | {"device_id": "media-pc", "app": APP})
    frame["controls"] = {
        "version": 1, "permissions": {"media": True}, "power": {},
        "values": dict(CAPABILITIES, win_media_state="Playing", win_media_title="Track",
                       win_media_position=10.0, win_media_duration=180.0,
                       win_media_shuffle=False, win_media_repeat="off",
                       win_audio_volume=50.0, win_audio_muted=False),
    }
    hello = {"device_id": "media-pc", "name": "Media PC", "app_version": "0.0.2-beta.17"}
    integration = await loader.async_get_integration(hass, "what")
    await integration.async_get_component()
    from custom_components.what.api import WhatClient
    from custom_components.what.protocol import StreamState

    stream = StreamState()
    sent = []

    async def incoming(payload):
        return await stream.async_accept(copy.deepcopy(payload), "media-pc")

    async def connect(client):
        client.commands = True
        client.ws = AsyncMock(closed=False)
        return dict(hello), await incoming(copy.deepcopy(frame))

    async def receive(client):
        await asyncio.Event().wait()

    async def command(action, args=None, *, timeout=12):
        sent.append((action, args or {}))
        return {"ok": True}

    try:
        with patch.object(WhatClient, "connect", connect), \
                patch.object(WhatClient, "receive_snapshot", receive), \
                patch.object(WhatClient, "command", AsyncMock(side_effect=command)):
            assert await async_setup_component(hass, "what", {
                "http": {"server_host": "127.0.0.1", "server_port": unused_tcp_port},
            })
            await hass.async_start()
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED

            player = _media_player_state(hass)
            assert player.state == "playing"
            features = player.attributes["supported_features"]
            for service, data, action, args in TRANSPORT:
                await hass.services.async_call(
                    "media_player", service,
                    {"entity_id": player.entity_id, **data}, blocking=True)
                assert sent[-1] == (action, args), service
            assert len(sent) == len(TRANSPORT)

            # A capability the PC does not report stays out of the entity's features.
            without_seek = copy.deepcopy(frame)
            del without_seek["controls"]["values"]["win_media_can_seek"]
            entry.runtime_data._accept(await incoming(without_seek))
            await hass.async_block_till_done()
            reduced = _media_player_state(hass).attributes["supported_features"]
            assert reduced & Feature.SEEK == 0
            assert reduced == features ^ Feature.SEEK
            count = len(sent)
            with pytest.raises(ServiceNotSupported):
                await hass.services.async_call(
                    "media_player", "media_seek",
                    {"entity_id": player.entity_id, "seek_position": 5.0}, blocking=True)
            assert len(sent) == count

            # Changing routes can withhold all flags without revoking volume control.
            restricted = copy.deepcopy(frame)
            for key in CAPABILITIES:
                del restricted["controls"]["values"][key]
            restricted["controls"]["values"]["win_media_can_play"] = False
            entry.runtime_data._accept(await incoming(restricted))
            await hass.async_block_till_done()
            volume_only = Feature.VOLUME_SET | Feature.VOLUME_MUTE | Feature.VOLUME_STEP
            assert _media_player_state(hass).attributes["supported_features"] == volume_only
            with pytest.raises(ServiceNotSupported):
                await hass.services.async_call(
                    "media_player", "media_play", {"entity_id": player.entity_id}, blocking=True)
            assert len(sent) == count
            entry.runtime_data._accept(await incoming(frame))
            await hass.async_block_till_done()
            assert _media_player_state(hass).attributes["supported_features"] == features

            # Commands never leave while the PC has the media permission off.
            denied = copy.deepcopy(frame)
            denied["controls"]["permissions"]["media"] = False
            entry.runtime_data._accept(await incoming(denied))
            await hass.async_block_till_done()
            assert _media_player_state(hass).state == "unavailable"
            # Home Assistant drops unavailable entities from service calls, so
            # the permission gate itself must raise on the entity.
            entity = hass.data["entity_components"]["media_player"].get_entity(player.entity_id)
            with pytest.raises(HomeAssistantError, match="Enable this remote control"):
                await entity.async_media_play()
            await hass.services.async_call(
                "media_player", "media_play",
                {"entity_id": player.entity_id}, blocking=True)
            assert len(sent) == count
    finally:
        await hass.async_stop()
