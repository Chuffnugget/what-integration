"""Album art reaches the media player as a loadable, fresh entity_picture.

Regression: /api/image_proxy rejects unauthenticated requests and the
frontend media dialog renders entity_picture in a plain <img> tag without
an auth header or cache-busting. The media player must therefore:

* build a tokenized proxy URL (the image entity publishes its current
  access_token as a state attribute) — the bare path 403s and blanks the
  cover;
* change the URL whenever the art changes (&v= digest) — a stable URL
  would keep showing the previous track's cover from the browser cache;
* refresh on image-entity state writes the media player would never see
  through changed_ids (HA's 5-minute proxy-token rotation timer, art
  disappearing) — image.py pokes it for exactly that.
"""
import asyncio
import base64
import copy
import hashlib
import shutil
import sys
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import HomeAssistant
from homeassistant import loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.components.image.const import DATA_COMPONENT
from homeassistant.config_entries import ConfigEntry, ConfigEntries, ConfigEntryState
from homeassistant.setup import async_setup_component
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame as ha_frame

JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"x" * 300 + b"\xff\xd9").decode()
JPEG2 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"y" * 400 + b"\xff\xd9").decode()
V1 = hashlib.sha256(JPEG.encode()).hexdigest()[:12]
V2 = hashlib.sha256(JPEG2.encode()).hexdigest()[:12]
ART_ID = "win_media_album_art"


def _art_row(available=True, value=JPEG):
    return {
        "id": ART_ID, "source": "windows", "group": "Media", "name": "Album art",
        "kind": "image", "available": available, "value": value,
    }


def _media_player_state(hass):
    return next(
        s for s in hass.states.async_all("media_player")
        if "windows_media" in s.entity_id
    )


@pytest.mark.asyncio
async def test_media_player_entity_picture_tracks_the_album_art(tmp_path, unused_tcp_port):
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
    sys.path.insert(0, str(root / "tests"))
    from test_protocol import SNAPSHOT, APP

    frame = copy.deepcopy(SNAPSHOT | {"device_id": "art-pc", "app": APP})
    frame["sensors"].append(_art_row())
    controls = frame.setdefault("controls", {})
    controls.setdefault("values", {}).update(
        {"win_media_state": "Playing", "win_media_title": "Victory Lap"})
    # WindowsControlEntity.available requires the PC's "media" permission.
    controls.setdefault("permissions", {})["media"] = True
    hello = {"device_id": "art-pc", "name": "Art PC", "app_version": "0.0.1-beta.16"}
    integration = await loader.async_get_integration(hass, "what")
    await integration.async_get_component()
    from custom_components.what.api import WhatClient

    async def connect(client):
        client.commands = True
        client.ws = AsyncMock(closed=False)
        return dict(hello), copy.deepcopy(frame)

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
            # Keep the coordinator healthy and force state rewrites, the way
            # the live stream does (the mocked receive_snapshot never yields).
            coordinator._accept(copy.deepcopy(frame))
            await hass.async_block_till_done()

            # --- 1. The picture URL is tokenized and carries the art digest.
            art_entity_id = coordinator.album_art_entity_id
            assert art_entity_id is not None
            art_state = hass.states.get(art_entity_id)
            assert art_state is not None
            token = art_state.attributes.get("access_token")
            assert token
            player = _media_player_state(hass)
            assert player.state == "playing"
            assert player.attributes.get("entity_picture") == (
                f"/api/image_proxy/{art_entity_id}?token={token}&v={V1}"
            )

            # --- 2. A new track produces a new URL, so the <img> refetches.
            changed = copy.deepcopy(frame)
            for row in changed["sensors"]:
                if row["id"] == ART_ID:
                    row["value"] = JPEG2
            changed["controls"]["values"]["win_media_title"] = "Second Track"
            coordinator._accept(changed)
            await hass.async_block_till_done()
            assert _media_player_state(hass).attributes.get("entity_picture") == (
                f"/api/image_proxy/{art_entity_id}?token={token}&v={V2}"
            )

            # --- 3. HA rotates image proxy tokens on a timer and rewrites
            # image state without touching readings; the poke must carry the
            # new token into the media player's attributes.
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

            # --- 4. When the PC stops sending art, the image entity goes
            # unavailable and the media player drops the picture.
            stopped = copy.deepcopy(frame)
            for row in stopped["sensors"]:
                if row["id"] == ART_ID:
                    row["available"] = False
                    row["value"] = None
            coordinator._accept(stopped)
            await hass.async_block_till_done()
            assert hass.states.get(art_entity_id).state == "unavailable"
            assert _media_player_state(hass).attributes.get("entity_picture") is None
    finally:
        await hass.async_stop()
