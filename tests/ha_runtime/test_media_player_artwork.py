"""Exercise the actual image proxy, coordinator updates and media player."""
import asyncio
import base64
import copy
import hashlib
import io
import shutil
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import HomeAssistant
from homeassistant import loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.components.image.const import DATA_COMPONENT
from homeassistant.config_entries import ConfigEntry, ConfigEntries, ConfigEntryState
from homeassistant.setup import async_setup_component
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame as ha_frame

from homeassistant.helpers.update_coordinator import UpdateFailed
from PIL import Image


def _cover(colour):
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), colour).save(buffer, "JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


JPEG = _cover("red")
JPEG2 = _cover("blue")
V1 = hashlib.sha256(JPEG.encode()).hexdigest()[:12]
V2 = hashlib.sha256(JPEG2.encode()).hexdigest()[:12]
ART_ID = "win_media_album_art"


def _art_row(available=True, value=JPEG):
    return {
        "id": ART_ID, "source": "windows", "group": "Media", "name": "Album art",
        "kind": "image", "unit": "", "type": 0, "available": available, "value": value,
    }


def _media_player_state(hass):
    return next(
        s for s in hass.states.async_all("media_player")
        if "windows_media" in s.entity_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_cover", [True, False], ids=["first-frame", "later-cover"])
async def test_media_player_entity_picture_tracks_the_album_art(
    tmp_path, unused_tcp_port, initial_cover, monkeypatch
):
    root = Path(__file__).resolve().parents[2]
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
        domain="what", title="Art PC", unique_id="art-pc", version=1, minor_version=1,
        data={"host": "127.0.0.1", "port": 1, "token": "a" * 64, "fingerprint": "00" * 32},
        options={"remote_enabled": False}, source="user",
        discovery_keys=MappingProxyType({}), subentries_data=[])
    monkeypatch.syspath_prepend(str(root / "tests"))
    from test_protocol import SNAPSHOT, APP, MARKERS_ONLY

    frame = copy.deepcopy(SNAPSHOT | {"device_id": "art-pc", "app": APP})
    frame["sensors"].append(_art_row())
    frame["controls"] = {
        "version": 1, "permissions": {"media": True}, "power": {},
        "values": {"win_media_state": "Playing", "win_media_title": "Victory Lap"},
    }
    hello = {"device_id": "art-pc", "name": "Art PC", "app_version": "0.0.1-beta.16"}
    integration = await loader.async_get_integration(hass, "what")
    await integration.async_get_component()
    from custom_components.what.api import WhatClient
    from custom_components.what.protocol import StreamState

    stream = StreamState()

    async def incoming(payload):
        return await stream.async_accept(copy.deepcopy(payload), "art-pc")

    async def connect(client):
        client.commands = True
        client.ws = AsyncMock(closed=False)
        initial = copy.deepcopy(frame)
        if not initial_cover:
            initial["sensors"][-1] = _art_row(False, None)
        return dict(hello), await incoming(initial)

    async def receive(client):
        await asyncio.Event().wait()

    try:
        with patch.object(WhatClient, "connect", connect), \
                patch.object(WhatClient, "receive_snapshot", receive):
            assert await async_setup_component(hass, "what", {
                "http": {"server_host": "127.0.0.1", "server_port": unused_tcp_port},
            })
            await hass.async_start()
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            coordinator = entry.runtime_data
            if not initial_cover:
                assert coordinator.album_art_entity_id is None
                assert not hass.states.async_all("image")
                coordinator._accept(await incoming(frame))
                await hass.async_block_till_done()
            # No second push should be required to display the first cover.
            art_entity_id = coordinator.album_art_entity_id
            assert art_entity_id is not None
            art_state = hass.states.get(art_entity_id)
            assert art_state.state not in {"unknown", "unavailable"}
            token = art_state.attributes.get("access_token")
            assert token
            player = _media_player_state(hass)
            assert player.state == "playing"
            assert player.attributes.get("entity_picture") == (
                f"/api/image_proxy/{art_entity_id}?token={token}&v={V1}"
            )

            # The Desktop route may request an image only when the player and the
            # image are both shared. No bearer URL is passed to a widget.
            from custom_components.what.desktop_catalog import DesktopCatalog, VIEW
            from custom_components.what.desktop_bridge import DesktopBridge
            registry = er.async_get(hass)
            art_registry_id = registry.async_get(art_entity_id).id
            viewer = SimpleNamespace(entry_id="viewer", options={VIEW: [player.entity_id]})
            catalog = DesktopCatalog(hass, viewer)

            def desktop_cover():
                row = catalog.row({"entity_id": player.entity_id})
                assert token not in str(row) and "/api/image_proxy" not in str(row)
                return row.get("artwork")

            assert desktop_cover() is None
            viewer.options = {VIEW: [player.entity_id, art_registry_id]}
            first_cover = desktop_cover()
            assert first_cover == {"entity_id": art_entity_id, "registry_id": art_registry_id, "revision": art_state.state}

            async def desktop_preview(reference, expected):
                # Use the same independent image request as the Qt player.
                socket = AsyncMock()
                bridge = DesktopBridge(hass, viewer, socket)
                try:
                    binding = {key: reference[key] for key in ("entity_id", "registry_id")}
                    await bridge.submit({"op": "detail", "id": uuid4().hex, "kind": "image", "binding": binding})
                    await hass.async_block_till_done()
                    socket.send_json.assert_awaited_once()
                    reply = socket.send_json.await_args.args[0]
                    assert reply["ok"] is (expected is not None)
                    assert token not in str(reply) and "/api/image_proxy" not in str(reply)
                    if expected is None:
                        assert "data" not in reply
                        return
                    header, encoded = reply["data"]["image"].split(",", 1)
                    assert header == "data:image/jpeg;base64"
                    with Image.open(io.BytesIO(base64.b64decode(encoded))) as actual, \
                            Image.open(io.BytesIO(base64.b64decode(expected))) as wanted:
                        assert actual.size == wanted.size
                        assert actual.convert("RGB").getpixel((8, 8)) == wanted.convert("RGB").getpixel((8, 8))
                finally:
                    await bridge.close()

            await desktop_preview(first_cover, JPEG)

            async def fetch_art(expected):
                url = _media_player_state(hass).attributes["entity_picture"]
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://127.0.0.1:{unused_tcp_port}{url}") as response:
                        assert response.status == 200
                        assert response.content_type == "image/jpeg"
                        assert await response.read() == base64.b64decode(expected)

            await fetch_art(JPEG)
            # last_reported changes on every state write, even if values match.
            previous = (art_state.last_reported, player.last_reported)
            unrelated = copy.deepcopy(frame)
            unrelated["sensors"][0]["value"] = 72
            coordinator._accept(await incoming(unrelated))
            await hass.async_block_till_done()
            assert previous == (hass.states.get(art_entity_id).last_reported,
                                _media_player_state(hass).last_reported)

            # A broken picture clears the player, but other sensors keep updating.
            for sample, error in enumerate(({"value": MARKERS_ONLY}, {"group": None}), 73):
                bad = copy.deepcopy(frame)
                bad["sensors"][0]["value"] = sample
                bad["sensors"][-1].update(error)
                coordinator._accept(await incoming(bad))
                await hass.async_block_till_done()
                assert coordinator.readings["1_0_1"]["value"] == sample
                assert hass.states.get(art_entity_id).state == "unavailable"
                assert _media_player_state(hass).attributes.get("entity_picture") is None
                coordinator._accept(await incoming(frame))
                await hass.async_block_till_done()
                await fetch_art(JPEG)

            # Same artist and track, different cover.
            changed = copy.deepcopy(frame)
            for row in changed["sensors"]:
                if row["id"] == ART_ID:
                    row["value"] = JPEG2
            coordinator._accept(await incoming(changed))
            await hass.async_block_till_done()
            assert _media_player_state(hass).attributes.get("entity_picture") == (
                f"/api/image_proxy/{art_entity_id}?token={token}&v={V2}"
            )

            await fetch_art(JPEG2)

            second_cover = desktop_cover()
            assert second_cover and second_cover != first_cover
            await desktop_preview(second_cover, JPEG2)
            viewer.options = {VIEW: [player.entity_id]}
            assert desktop_cover() is None
            await desktop_preview(second_cover, None)
            viewer.options = {VIEW: [player.entity_id, art_registry_id]}
            assert desktop_cover() == second_cover
            await desktop_preview(second_cover, JPEG2)

            # HA rotates proxy tokens without sending a coordinator update.
            art_entity = next(
                e for e in hass.data[DATA_COMPONENT].entities
                if e.entity_id == art_entity_id
            )
            old_token = art_entity.access_tokens[-1]
            assert token == old_token
            art_entity.async_update_token()
            art_entity.async_write_ha_state()
            await hass.async_block_till_done()
            rotated = art_entity.access_tokens[-1]
            assert rotated != old_token
            assert _media_player_state(hass).attributes.get("entity_picture") == (
                f"/api/image_proxy/{art_entity_id}?token={rotated}&v={V2}"
            )

            await fetch_art(JPEG2)

            # The coordinator keeps its last readings during an outage. The
            # old URL must no longer yield the cached image.
            coordinator.async_set_update_error(UpdateFailed("Test disconnect"))
            await hass.async_block_till_done()
            assert hass.states.get(art_entity_id).state == "unavailable"
            assert _media_player_state(hass).attributes.get("entity_picture") is None
            assert await art_entity.async_image() is None
            assert desktop_cover() is None
            coordinator._accept(await incoming(changed))
            await hass.async_block_till_done()
            await fetch_art(JPEG2)

            # An active media session can lose its artwork.
            stopped = copy.deepcopy(frame)
            for row in stopped["sensors"]:
                if row["id"] == ART_ID:
                    row["available"] = False
                    row["value"] = None
            coordinator._accept(await incoming(stopped))
            await hass.async_block_till_done()
            assert hass.states.get(art_entity_id).state == "unavailable"
            assert _media_player_state(hass).attributes.get("entity_picture") is None
            assert await art_entity.async_image() is None
            assert desktop_cover() is None
            coordinator._accept(await incoming(frame))
            await hass.async_block_till_done()
            await fetch_art(JPEG)

            renamed = "image.renamed_cover"
            er.async_get(hass).async_update_entity(art_entity_id, new_entity_id=renamed)
            await hass.async_block_till_done()
            assert coordinator.album_art_entity_id == renamed
            assert desktop_cover()["entity_id"] == renamed
            await desktop_preview(desktop_cover(), JPEG)
            assert coordinator._entity_ids([ART_ID]) == [renamed]
            assert f"/{renamed}?" in _media_player_state(hass).attributes["entity_picture"]
            await fetch_art(JPEG)

            coordinator._accept(await incoming(frame | {"sensors": frame["sensors"][:-1]}))
            await hass.async_block_till_done()
            assert _media_player_state(hass).attributes.get("entity_picture") is None
            assert await art_entity.async_image() is None
            assert desktop_cover() is None
    finally:
        await hass.async_stop()
