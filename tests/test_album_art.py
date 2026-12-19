"""Album-art image entity behaviour, independent of a Home Assistant install."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import importlib
import sys
import types

import pytest
import test_protocol  # Registers the what_under_test package alias.


COVER = test_protocol.COVER
ART = "win_media_album_art"


class _ImageEntity:
    _attr_content_type = None
    _attr_image_last_updated = None

    def __init__(self, hass, verify_ssl=False):
        self.hass = hass


class _WhatEntity:
    def __init__(self, coordinator, identifier, name):
        self.coordinator = coordinator
        self.name = name

    @property
    def available(self):
        return self.coordinator.last_update_success

    def _handle_coordinator_update(self):
        pass


class _Clock:
    """Deterministic utcnow so timestamp-change assertions never race."""

    def __init__(self):
        self.value = datetime(2026, 12, 9, tzinfo=timezone.utc)

    def utcnow(self):
        self.value += timedelta(milliseconds=1)
        return self.value


def validated_row(**changes):
    data = test_protocol.SNAPSHOT | {"sensors": [test_protocol.album_row(**changes)]}
    rows = test_protocol.validate_message(data, "snapshot")["sensors"]
    return rows[0] if rows else None


def coordinator_with(value=None, available=True):
    readings = {}
    if value is not None or not available:
        readings[ART] = validated_row(available=available, value=value)
    return types.SimpleNamespace(readings=readings, hass=object(), last_update_success=True)


@pytest.fixture
def album_art(monkeypatch):
    clock = _Clock()
    modules = {}
    for name, values in {
        "homeassistant": {},
        "homeassistant.components": {},
        "homeassistant.components.image": {"ImageEntity": _ImageEntity},
        "homeassistant.helpers": {},
        "homeassistant.helpers.event": {"async_track_state_change_event": None},
        "homeassistant.helpers.dispatcher": {"async_dispatcher_send": None},
        "homeassistant.core": {"callback": lambda fn: fn},
        "homeassistant.util": {},
        "homeassistant.util.dt": {"utcnow": clock.utcnow},
        "what_under_test.entity": {"WhatEntity": _WhatEntity},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(values)
        modules[name] = module
        monkeypatch.setitem(sys.modules, name, module)
    # Wire parent attributes so "from package import submodule" resolves
    # against the stubs exactly as it does against the real packages.
    modules["homeassistant"].components = modules["homeassistant.components"]
    modules["homeassistant.components"].image = modules["homeassistant.components.image"]
    modules["homeassistant.util"].dt = modules["homeassistant.util.dt"]
    name = "what_under_test.image"
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    yield module, clock
    sys.modules.pop(name, None)


def test_image_entity_is_unavailable_without_art(album_art):
    module, _ = album_art
    entity = module.WindowsAlbumArt(coordinator_with())
    assert not entity.available
    assert asyncio.run(entity.async_image()) is None


def test_entity_name_matches_the_sensor_naming_convention(album_art):
    # sensor.py names sensor entities "<group> <name>" ("Media Artist", ...);
    # the image entity must read the same way beside them.
    module, _ = album_art
    assert module.WindowsAlbumArt(coordinator_with()).name == "Media Album art"
    coordinator = coordinator_with(COVER)
    coordinator.readings[ART].update(group="Media", name="Album art")
    assert module.WindowsAlbumArt(coordinator).name == "Media Album art"


def test_image_entity_serves_decoded_jpeg(album_art):
    module, _ = album_art
    art = COVER
    entity = module.WindowsAlbumArt(coordinator_with(art))
    assert entity.available
    assert asyncio.run(entity.async_image()) == base64.b64decode(art)


def test_image_entity_rejects_garbage_values(album_art):
    module, _ = album_art
    entity = module.WindowsAlbumArt(coordinator_with("not base64!"))
    assert asyncio.run(entity.async_image()) is None


def test_unavailable_row_is_not_served(album_art):
    module, _ = album_art
    art = COVER
    entity = module.WindowsAlbumArt(coordinator_with(art, available=False))
    assert not entity.available
    assert asyncio.run(entity.async_image()) is None


def test_setup_waits_for_the_reading_before_creating(album_art):
    module, _ = album_art
    added = []
    coordinator = coordinator_with()
    listeners = []
    coordinator.async_add_listener = lambda fn, context: listeners.append(fn)
    entry = types.SimpleNamespace(runtime_data=coordinator, async_on_unload=lambda fn: None)
    asyncio.run(module.async_setup_entry(None, entry, added.extend))
    assert added == []
    for row in [test_protocol.album_row(available=False, value=None),
                test_protocol.album_row(value="AAAA"), test_protocol.album_row(kind="text"),
                test_protocol.album_row(source="custom")]:
        coordinator.readings[ART] = row
        listeners[0]()
        assert added == []
    coordinator.readings[ART] = validated_row()
    listeners[0]()
    assert len(added) == 1
    # The listener stays registered but must never add a second entity.
    listeners[0]()
    assert len(added) == 1


def test_setup_creates_immediately_when_reading_exists(album_art):
    module, _ = album_art
    added = []
    coordinator = coordinator_with(COVER)
    coordinator.async_add_listener = lambda fn, context: None
    entry = types.SimpleNamespace(runtime_data=coordinator, async_on_unload=lambda fn: None)
    asyncio.run(module.async_setup_entry(None, entry, added.extend))
    assert len(added) == 1


def test_coordinator_update_marks_only_changed_art(album_art):
    module, _ = album_art
    coordinator = coordinator_with(COVER)
    entity = module.WindowsAlbumArt(coordinator)
    assert entity.identifier == entity.coordinator_context == ART
    first = entity._attr_image_last_updated
    assert first is not None
    # An unchanged reading must not trigger a frontend refetch.
    entity._handle_coordinator_update()
    assert entity._attr_image_last_updated == first
    coordinator.readings[ART] = validated_row(value=COVER.replace("SkZJ", "SkZK"))
    entity._handle_coordinator_update()
    assert entity._attr_image_last_updated > first
    coordinator.readings[ART] = test_protocol.album_row(available=False, value=None)
    entity._handle_coordinator_update()
    assert not entity.available
