"""Exercise the dashboard permission and framing against Core's real registry classes."""
import asyncio
from base64 import b64decode
import json
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from homeassistant.components.lovelace import LovelaceData
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.dashboard import LovelaceStorage, LovelaceYAML

from custom_components.what.desktop_bridge import DesktopBridge
from custom_components.what.desktop_catalog import DASHBOARD_IMPORT, DESKTOP_ACCESS, VIEW_ALL

pytestmark = pytest.mark.asyncio
GRANTS = {DASHBOARD_IMPORT: True, VIEW_ALL: True, DESKTOP_ACCESS: "view"}


class Socket:
    def __init__(self):
        self.frames = []

    async def send_json(self, frame):
        self.frames.append(frame)


@pytest_asyncio.fixture
async def bridge(flow_hass, paired_entry):
    flow_hass.config_entries.async_update_entry(paired_entry, options=GRANTS.copy())
    flow_hass.data[LOVELACE_DATA] = LovelaceData(
        resource_mode="storage", dashboards={}, resources=None, yaml_dashboards={})
    session = DesktopBridge(flow_hass, paired_entry, Socket(), remote=True)
    try:
        yield session
    finally:
        await session.close()


def storage(hass, path="tablet-view", *, admin=False):
    info = {"title": "Tablet", "url_path": path, "require_admin": admin, "id": path}
    source = LovelaceStorage(hass, info if path is not None else None)
    hass.data[LOVELACE_DATA].dashboards[path] = source
    return source


async def request(bridge, op="dashboard_get", **payload):
    identifier = uuid4().hex
    await bridge._process(identifier, {"op": op, **payload})
    return [frame for frame in bridge.ws.frames if frame.get("id") == identifier]


def decode(frames):
    chunks = []
    for index, frame in enumerate(frames):
        assert frame["type"] == "desktop_result" and frame["ok"]
        assert len(json.dumps(frame)) <= 500_000
        data = frame["data"]
        assert data["part"] == index and data["parts"] == len(frames)
        chunks.append(b64decode(data["chunk"], validate=True))
        assert len(chunks[-1]) <= 192 * 1024
    return json.loads(b"".join(chunks))


@pytest.mark.parametrize("options", [{}, {VIEW_ALL: True}, {DASHBOARD_IMPORT: "true"}, {DASHBOARD_IMPORT: True},
                                     {DASHBOARD_IMPORT: True, VIEW_ALL: False}])
async def test_disabled_unless_explicitly_granted(bridge, paired_entry, options):
    source = storage(bridge.hass)
    bridge.hass.config_entries.async_update_entry(paired_entry, options=options)
    await bridge.start()
    assert "dashboard_import" not in bridge.ws.frames[0]
    with patch.object(source, "async_load") as load:
        for op in ("dashboard_list", "dashboard_get"):
            result, = await request(bridge, op, url_path="tablet-view")
            assert not result["ok"] and "Allow dashboard imports" in result["message"]
        load.assert_not_called()


async def test_default_path_admin_privacy_and_generated_boards(bridge):
    hass = bridge.hass
    default = storage(hass, None)
    private = storage(hass, "private-panel", admin=True)
    tablet = storage(hass)
    await storage(hass, "map").async_save({"strategy": {"type": "map"}})
    await bridge.start()
    assert bridge.ws.frames[0]["dashboard_import"] is True
    with patch.object(private, "async_load") as load:
        listed, = await request(bridge, "dashboard_list")
        assert listed["data"]["dashboards"] == [{"title": "Tablet", "url_path": "tablet-view"}]
        for key in ("private-panel", "missing", "../ui-lovelace.yaml", None, {}, ["tablet-view"]):
            result, = await request(bridge, url_path=key)
            assert not result["ok"] and "data" not in result
        load.assert_not_called()
    await tablet.async_save({"strategy": {"type": "map"}})
    for key in ("", "tablet-view"):
        result, = await request(bridge, url_path=key)
        assert not result["ok"] and "saved views" in result["message"]
    await default.async_save({"views": [{"title": "My home"}]})
    listed, = await request(bridge, "dashboard_list")
    assert listed["data"]["dashboards"][0] == {"title": "Overview", "url_path": ""}
    assert decode(await request(bridge, url_path=""))["views"][0]["title"] == "My home"
    # A named /lovelace entry shadows the old default, even if it is private.
    storage(hass, "lovelace", admin=True)
    result, = await request(bridge, url_path="")
    assert not result["ok"]
    listed, = await request(bridge, "dashboard_list")
    assert listed["data"]["dashboards"] == [{"title": "Tablet", "url_path": "tablet-view"}]


async def test_storage_round_trip_large_utf8_and_cutoff(bridge):
    source = storage(bridge.hass)
    config = {"views": [{"type": "custom:horizontal-layout", "cards": [
        {"type": "custom:button-card", "name": "[[[ return 'text'; ]]]", "entity": "sensor.desk"}]},
        {"title": "⌂" * 690000, "cards": []}], "button_card_templates": {"fixture": {}}}
    await source.async_save(config)
    frames = await request(bridge, url_path="tablet-view")
    assert len(frames) == 11 and decode(frames) == config
    await source.async_save({"views": [{"title": "x" * (2 * 1024 * 1024)}]})
    error, = await request(bridge, url_path="tablet-view")
    assert not error["ok"] and "2 MiB" in error["message"]


async def test_yaml_and_credentials_never_resolve_special_tags(bridge, tmp_path):
    hass = bridge.hass
    path = tmp_path / "my-dashboard.yaml"
    source = LovelaceYAML(hass, "my-dashboard", {"filename": path.name, "require_admin": False, "title": "YAML"})
    hass.data[LOVELACE_DATA].dashboards["my-dashboard"] = source
    with patch.object(source, "async_load") as load:
        path.write_text("views:\n  - title: Desk\n    cards: []\n", encoding="utf-8")
        assert decode(await request(bridge, url_path="my-dashboard")) == {"views": [{"title": "Desk", "cards": []}]}
        for tag in ("!secret", "!env_var", "!include"):
            path.write_text(f"views: [{{title: {tag} private}}]", encoding="utf-8")
            error, = await request(bridge, url_path="my-dashboard")
            assert not error["ok"] and "private" not in json.dumps(error)
        load.assert_not_called()
    board = storage(hass)
    for card in [{"api_key": "private"}, {"url": "https://a:private@example.test/"},
                 {"image": "/api/camera?%74oken=private"}, {"action": {"data": {"code": "private"}}}]:
        await board.async_save({"views": [{"cards": [card]}]})
        error, = await request(bridge, url_path="tablet-view")
        assert not error["ok"] and "private" not in json.dumps(error)


@pytest.mark.parametrize("change", ["grant", "admin", "replacement"])
async def test_revocation_stops_remaining_frames(bridge, paired_entry, change):
    hass = bridge.hass
    source = storage(hass)
    await source.async_save({"views": [{"title": "x" * 500000}]})
    send = bridge.ws.send_json

    async def revoke(frame):
        await send(frame)
        if change == "grant":
            hass.config_entries.async_update_entry(paired_entry, options={})
            hass.config_entries.async_update_entry(paired_entry, options=GRANTS.copy())
        elif change == "admin":
            source.config["require_admin"] = True
        else:
            storage(hass)

    with patch.object(bridge.ws, "send_json", side_effect=revoke):
        first, error = await request(bridge, url_path="tablet-view")
        assert first["ok"] and first["data"]["part"] == 0
        assert not error["ok"] and "data" not in error


@pytest.mark.parametrize("settings", [
    {"headers": {"X-Auth-Token": "private"}},
    {"headers": {"Cookie": "private"}},
    {"headers": {"Proxy-Authorization": "private"}},
    {"headers": ["Authorization: Basic private"]},
    {"url": "//user:private@example.test/view"},
    {"url": "/api/camera?x-api-key=private"},
    {"url": "/api/camera?api_password=private"},
    {"url": "/example?X-Amz-Signature=private"},
    {"url": "/example?X-Goog-Signature=private"},
    {"url": "/example?client_secret=private"},
    {"data": {"api_password": "private"}},
    {"url": "https://example.test/?refresh_token=private"},
    {"url": "https://example.test/?api-token=private"},
    {"data": {"passcode": "private"}},
    {"data": {"pin": 0}},
])
async def test_import_omits_common_credential_variants(bridge, settings):
    source = storage(bridge.hass)
    await source.async_save({"views": [{"cards": [{"type": "custom:example", **settings}]}]})
    error, = await request(bridge, url_path="tablet-view")
    assert not error["ok"] and "data" not in error and "credentials" in error["message"]
    assert "private" not in json.dumps(error)


async def test_ordinary_card_links_and_display_labels_are_preserved(bridge):
    source = storage(bridge.hass)
    dashboard = {"views": [{"cards": [
        {"type": "markdown", "content": "Coffee & cookies. Basic recipes."},
        {"type": "button", "tap_action": {"action": "url", "url_path": "/lovelace/feed?view=live#overview"}},
        {"type": "custom:example", "headers": {"Accept": "application/json"}, "pin": False},
    ]}]}
    await source.async_save(dashboard)
    assert decode(await request(bridge, url_path="tablet-view")) == dashboard


async def test_cancel_pending_fetch(bridge):
    source = storage(bridge.hass)
    started = asyncio.Event()

    async def load(force):
        started.set()
        await asyncio.Future()

    identifier = uuid4().hex
    with patch.object(source, "async_load", side_effect=load):
        await bridge.submit({"op": "dashboard_get", "id": identifier, "url_path": "tablet-view"})
        await asyncio.wait_for(started.wait(), 2)
        task = bridge.cancelable[identifier]
        result, = await request(bridge, "cancel", target=identifier)
        assert result["ok"]
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and not any(frame.get("id") == identifier for frame in bridge.ws.frames)
